"""
Node.js / TypeScript Ecosystem Detector.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from heurix.core.context import LanguageContext, MonorepoPackage, ProjectContext, ServiceRequirement
from heurix.core.drift import WorkspaceCoverage
from heurix.core.indexer import RepoIndexer
from heurix.core.monorepo import discover_monorepo_topology
from heurix.core.versions import satisfies_range
from heurix.detectors.base import BaseDetector
from heurix.detectors.python_detector import _extract_pg_credentials

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

# Used when nothing in the repo names a Node version: the current Active LTS line.
# Node 20 reached end of life in April 2026; Node 24 is Active LTS until October 2026
# and in maintenance until April 2028.
DEFAULT_NODE_VERSION = "24.x"

NODE_MOCK_SERVICES = {"redis-mock", "ioredis-mock", "pg-mem"}
SQLITE_ADAPTERS = {"sqlite3", "better-sqlite3", "sqlite", "@libsql/client", "sql.js"}

_PRISMA_DATASOURCE_RE = re.compile(
    r"datasource\s+\w+\s*\{[^}]*provider\s*=\s*[\"']([^\"']+)[\"']",
    re.DOTALL | re.IGNORECASE,
)
_TYPEORM_POSTGRES_RE = re.compile(
    r"type\s*[:=]\s*[\"']postgres(?:ql)?[\"']",
    re.IGNORECASE,
)
_ENGINE_MAJOR_RE = re.compile(r"(?:>=|\^|~|=|<=|<|>)?\s*v?(\d+)")
# A bare version in `engines.node` ("18", "v18.12", "18.x") is an exact pin, not a range.
_EXACT_ENGINE_RE = re.compile(r"^\s*=?\s*v?\d+(?:\.(?:\d+|x|\*))*\s*$", re.IGNORECASE)
# LTS lines tried, newest first, when the default does not satisfy an engines range.
_NODE_LTS_MAJORS = (26, 24, 22, 20, 18, 16, 14, 12)
_ROOT_VERSION_FILES = (".nvmrc", ".node-version", ".tool-versions")
# Directory names that hold test fixtures and demo apps rather than packages to ship.
_FIXTURE_DIRS = frozenset(
    {
        "__tests__",
        "__fixtures__",
        "__mocks__",
        "fixtures",
        "fixture",
        "test",
        "tests",
        "e2e",
        "playground",
        "playgrounds",
    }
)
# Above this many packages, a workspace gets one job that runs every package's scripts.
WORKSPACE_JOB_THRESHOLD = 15
_SCRIPT_KINDS = ("test", "build", "lint")
_ROOT_INDICATORS = (
    "package.json",
    ".nvmrc",
    ".node-version",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lockb",
    "bun.lock",
    "pnpm-workspace.yaml",
    "turbo.json",
    "nx.json",
)


def _join(base_dir: str, fname: str) -> str:
    return fname if base_dir == "." else f"{base_dir}/{fname}"


def _parse_node_version(raw: str) -> str | None:
    """'v22.11.0' -> '22.11.0', '24' -> '24.x', 'lts/*' or garbage -> None."""
    cleaned = raw.strip().lstrip("v")
    match_full = re.match(r"(\d+\.\d+(?:\.\d+)?)", cleaned)
    if match_full:
        return match_full.group(1)
    match_major = re.match(r"(\d+)\b", cleaned)
    return f"{match_major.group(1)}.x" if match_major else None


def _tool_versions_node(content: str) -> str | None:
    """Node version from an asdf/mise .tool-versions file ('nodejs 22.11.0' or 'node 22')."""
    for line in content.splitlines():
        parts = line.split("#", 1)[0].split()
        if len(parts) >= 2 and parts[0] in ("nodejs", "node"):
            return _parse_node_version(parts[1])
    return None


def _netlify_node_version(indexer: RepoIndexer, base_dir: str) -> str | None:
    """NODE_VERSION from netlify.toml [build.environment], when the Netlify build runs in base_dir."""
    content = indexer.read_text("netlify.toml") if indexer.has_file("netlify.toml") else None
    if not content:
        return None
    try:
        data = tomllib.loads(content)
    except (tomllib.TOMLDecodeError, ValueError):
        return None
    build = data.get("build")
    if not isinstance(build, dict):
        return None
    netlify_base = build.get("base")
    netlify_base = netlify_base.strip().strip("/").removeprefix("./") if isinstance(netlify_base, str) else ""
    if (netlify_base or ".") != base_dir:
        return None
    env = build.get("environment")
    value = env.get("NODE_VERSION") if isinstance(env, dict) else None
    return _parse_node_version(str(value)) if isinstance(value, (str, int)) else None


def _extract_engines_node_matrix(engine_spec: Any) -> list[str]:
    """
    Extract discrete Node.js major versions from `engines.node` when explicit `||`
    branches exist (e.g. `"18 || 20 || 22"` -> `["18.x", "20.x", "22.x"]`).
    Returns an empty list for single constraints without `||` or < 2 distinct majors.
    """
    if not isinstance(engine_spec, str) or "||" not in engine_spec:
        return []

    versions: list[str] = []
    for branch in engine_spec.split("||"):
        match = _ENGINE_MAJOR_RE.search(branch)
        if match:
            ver = f"{match.group(1)}.x"
            if ver not in versions:
                versions.append(ver)

    return versions if len(versions) >= 2 else []


def _node_version_for_engines(engine_spec: str) -> str | None:
    """
    The Node.js line to set up for an `engines.node` value.

    An exact pin ("18") stays as it is. A range (">=16.9.0") gets the default
    line when the default satisfies it, otherwise the newest LTS line that does,
    so CI does not run on the oldest, often end-of-life, version the range allows.
    Falls back to the first version named when no LTS line fits or the range
    cannot be parsed.
    """
    first = re.search(r"(\d+)", engine_spec)
    if first is None:
        return None
    minimum = f"{first.group(1)}.x"
    if _EXACT_ENGINE_RE.match(engine_spec):
        return minimum
    default_major = DEFAULT_NODE_VERSION.split(".", 1)[0]
    if satisfies_range(default_major, engine_spec):
        return DEFAULT_NODE_VERSION
    for major in _NODE_LTS_MAJORS:
        if satisfies_range(str(major), engine_spec):
            return f"{major}.x"
    return minimum


def _matches_scope(rel_path: str, base_dir: str, exclude_dirs: Sequence[str] = ()) -> bool:
    if base_dir != ".":
        return rel_path.startswith(f"{base_dir}/")
    return not any(rel_path.startswith(f"{d}/") for d in exclude_dirs)


def _has_real_postgres_adapter(
    indexer: RepoIndexer,
    active_deps: dict[str, Any],
    base_dir: str = ".",
    exclude_dirs: Sequence[str] = (),
) -> bool:
    """
    Verify that Node dependencies or ORM schemas declare an explicit PostgreSQL
    backing adapter rather than mock or embedded SQLite drivers.
    """
    if any(k in active_deps for k in ["pg", "pg-pool", "postgres", "@prisma/adapter-pg"]):
        return True

    if "prisma" in active_deps or "@prisma/client" in active_deps:
        for prisma_file in indexer.find_files("*.prisma"):
            if not _matches_scope(prisma_file, base_dir, exclude_dirs):
                continue
            schema_text = indexer.read_text(prisma_file) or ""
            match = _PRISMA_DATASOURCE_RE.search(schema_text)
            if match and match.group(1).strip().lower() in {"postgresql", "postgres", "cockroachdb"}:
                return True

    if "typeorm" in active_deps:
        for cfg_file in indexer.find_files("*ormconfig*") + indexer.find_files("*data-source*"):
            if not _matches_scope(cfg_file, base_dir, exclude_dirs):
                continue
            cfg_text = indexer.read_text(cfg_file) or ""
            if _TYPEORM_POSTGRES_RE.search(cfg_text):
                return True

    return False


def _package_manager_spec_file(
    indexer: RepoIndexer, base_dir: str, pkg_data: dict[str, Any], package_manager: str
) -> str | None:
    """
    The package.json (local, then repo root) whose `packageManager` pins `package_manager`; for
    Bun, also a `.bun-version` or a `.tool-versions` with a `bun` line.
    """
    prefix = f"{package_manager}@"
    local_spec = pkg_data.get("packageManager")
    if isinstance(local_spec, str) and local_spec.strip().startswith(prefix):
        return _join(base_dir, "package.json")
    if base_dir != "." and indexer.has_file("package.json"):
        try:
            root_data = json.loads(indexer.read_text("package.json") or "{}")
        except Exception:
            return None
        root_spec = root_data.get("packageManager") if isinstance(root_data, dict) else None
        if isinstance(root_spec, str) and root_spec.strip().startswith(prefix):
            return "package.json"
    if package_manager == "bun":
        # oven-sh/setup-bun reads `bun-version-file` from these too.
        for directory in dict.fromkeys((base_dir, ".")):
            if indexer.has_file(_join(directory, ".bun-version")):
                return _join(directory, ".bun-version")
            tool_versions = _join(directory, ".tool-versions")
            if indexer.has_file(tool_versions) and re.search(
                r"^bun\s+\S", indexer.read_text(tool_versions) or "", re.MULTILINE
            ):
                return tool_versions
    return None


def _pins_modern_yarn(indexer: RepoIndexer, spec_file: str | None) -> bool:
    """True when `packageManager` in `spec_file` names Yarn 2 or later."""
    if spec_file is None:
        return False
    try:
        spec = json.loads(indexer.read_text(spec_file) or "{}").get("packageManager")
    except (ValueError, AttributeError):
        return False
    match = re.match(r"yarn@(\d+)", spec.strip()) if isinstance(spec, str) else None
    return bool(match and int(match.group(1)) >= 2)


def _detect_node_lockfile(indexer: RepoIndexer, base_dir: str) -> tuple[str, str, str] | None:
    """Detect package manager, install command, and lockfile path inside `base_dir`."""
    pnpm_lock = _join(base_dir, "pnpm-lock.yaml")
    if indexer.has_file(pnpm_lock):
        return ("pnpm", "pnpm i --frozen-lockfile", pnpm_lock)

    yarn_lock = _join(base_dir, "yarn.lock")
    if indexer.has_file(yarn_lock):
        return ("yarn", "yarn install --frozen-lockfile", yarn_lock)

    bun_lockb = _join(base_dir, "bun.lockb")
    if indexer.has_file(bun_lockb):
        return ("bun", "bun install --frozen-lockfile", bun_lockb)

    bun_lock = _join(base_dir, "bun.lock")
    if indexer.has_file(bun_lock):
        return ("bun", "bun install --frozen-lockfile", bun_lock)

    pkg_lock = _join(base_dir, "package-lock.json")
    if indexer.has_file(pkg_lock):
        return ("npm", "npm ci", pkg_lock)

    return None


def _detect_node_unit_runner(
    indexer: RepoIndexer,
    base_dir: str,
    deps: dict[str, Any],
    scripts: dict[str, Any],
) -> str | None:
    """Detect unit test runner ('vitest', 'jest', or 'mocha') from scripts, deps, and config files."""
    raw_test = scripts.get("test")
    test_lower = raw_test.lower() if isinstance(raw_test, str) else ""

    for runner in ("vitest", "jest", "mocha"):
        if runner in test_lower:
            return runner

    has_vitest_cfg = any(
        indexer.has_file(_join(base_dir, f"vitest.config.{ext}")) for ext in ("ts", "js", "mts", "mjs", "cts", "cjs")
    )
    if "vitest" in deps or has_vitest_cfg:
        return "vitest"

    has_jest_cfg = any(
        indexer.has_file(_join(base_dir, f"jest.config.{ext}")) for ext in ("ts", "js", "mts", "mjs", "cts", "cjs")
    )
    if "jest" in deps or "@jest/core" in deps or has_jest_cfg:
        return "jest"

    if "mocha" in deps:
        return "mocha"

    return None


# `bun test`, `bunx tsc`, `deno test` as a command of a script (at its start or after `&&`, `;`,
# `|` and env assignments), not a path such as `scripts/bun-check.js`.
_RUNTIME_CMD_RE = re.compile(r"(?:^|&&|\|\||[;|(])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(bunx?|deno)(?=\s|$)")


def _script_runtimes(
    indexer: RepoIndexer, base_dir: str, pkg_data: dict[str, Any], package_manager: str, scripts: Sequence[str]
) -> dict[str, str]:
    """
    Runtimes the scripts the job runs call (`bun`, `deno`) that its package manager doesn't set
    up, with the version file their setup action reads ("" for none).
    """
    found: dict[str, str] = {}
    for script in scripts:
        for match in _RUNTIME_CMD_RE.finditer(script):
            runtime = "bun" if match[1] in ("bun", "bunx") else "deno"
            if runtime == package_manager or runtime in found:
                continue
            if runtime == "bun":
                found[runtime] = _package_manager_spec_file(indexer, base_dir, pkg_data, "bun") or ""
            else:
                found[runtime] = next(
                    (
                        path
                        for directory in dict.fromkeys((base_dir, "."))
                        for path in (_join(directory, ".dvmrc"), _join(directory, ".tool-versions"))
                        if indexer.has_file(path)
                        and (
                            path.endswith(".dvmrc")
                            or re.search(r"^deno\s+\S", indexer.read_text(path) or "", re.MULTILINE)
                        )
                    ),
                    "",
                )
    return found


# `npm init` and starter templates ship a test script that prints a message and fails.
_PLACEHOLDER_TEST_RE = re.compile(r"""(?:echo\s+(?:"[^"]*"|'[^']*'|[^&;|"']*)\s*(?:&&|;)\s*)?exit\s+[1-9]\d*""")
# package.json scripts that run the E2E suite, most specific first.
_E2E_SCRIPT_KEYS = {
    "playwright": ("test:e2e", "e2e", "test:playwright", "playwright"),
    "cypress": ("test:e2e", "e2e", "test:cypress", "cypress"),
}


# Skips types: `import type {...} from` and `import('@playwright/test').Browser`.
_PW_TEST_MODULE_RE = re.compile(
    r"""(?:\bimport\s+(?!type\b)(?P<named>[^;'"`]*?)\s*\bfrom\s*|\b(?:import|require)\s*\(\s*)"""
    r"""['"]@playwright/test['"](?!\s*\)\s*\.\s*[A-Z])"""
)
_JS_GLOBS = ("*.ts", "*.tsx", "*.mts", "*.cts", "*.js", "*.jsx", "*.mjs", "*.cjs")


def _playwright_only_launches_browsers(indexer: RepoIndexer, base_dir: str, exclude_dirs: Sequence[str]) -> bool:
    """
    Whether every file that loads `@playwright/test` takes only browsers from it, such as Svelte's
    `import { chromium } from '@playwright/test'` in Vitest suites. `playwright test` fails there.
    """
    found = False
    for glob in _JS_GLOBS:
        for path in indexer.find_files(glob):
            if not _matches_scope(path, base_dir, exclude_dirs):
                continue
            text = indexer.read_text(path) or ""
            if "@playwright/test" not in text:
                continue
            for match in _PW_TEST_MODULE_RE.finditer(_strip_js_comments(text)):
                names = match["named"]
                # A default, namespace or dynamic import can reach `test` in ways this doesn't follow.
                if names is None or not names.startswith("{") or re.search(r"\b(?:test|default)\b", names):
                    return False
                found = True
    return found


def _detect_node_e2e_runner(
    indexer: RepoIndexer,
    base_dir: str,
    deps: dict[str, Any],
    scripts: dict[str, Any],
    package_manager: str,
    exclude_dirs: Sequence[str] = (),
) -> tuple[str | None, str | None]:
    """Detect E2E test runner ('playwright' or 'cypress') and resolved command without prompting."""
    script_values = [val.lower() for val in scripts.values() if isinstance(val, str)]

    has_playwright_cfg = any(
        indexer.has_file(_join(base_dir, f"playwright.config.{ext}"))
        for ext in ("ts", "js", "mts", "mjs", "cts", "cjs")
    )
    # The `playwright` package is only the browser library: Vitest's browser mode uses it too, and
    # `playwright test` finds nothing there. It counts when the project has an E2E script to run.
    has_e2e_script = any(
        isinstance(scripts.get(key), str) and scripts[key].strip() for key in _E2E_SCRIPT_KEYS["playwright"]
    )
    has_playwright = (
        has_playwright_cfg
        or any(re.search(r"\bplaywright\s+test\b", val) for val in script_values)
        or (has_e2e_script and ("playwright" in deps or any("playwright" in val for val in script_values)))
        or (
            "@playwright/test" in deps
            and (has_e2e_script or not _playwright_only_launches_browsers(indexer, base_dir, exclude_dirs))
        )
    )

    has_cypress_cfg = indexer.has_file(_join(base_dir, "cypress.json")) or any(
        indexer.has_file(_join(base_dir, f"cypress.config.{ext}")) for ext in ("ts", "js", "mts", "mjs")
    )
    has_cypress = "cypress" in deps or has_cypress_cfg or any("cypress" in val for val in script_values)

    if has_playwright:
        e2e_runner = "playwright"
        default_subcmd = "playwright test"
    elif has_cypress:
        e2e_runner = "cypress"
        default_subcmd = "cypress run"
    else:
        return None, None

    e2e_cmd: str | None = None
    for key in _E2E_SCRIPT_KEYS[e2e_runner]:
        val = scripts.get(key)
        if isinstance(val, str) and val.strip():
            e2e_cmd = f"{package_manager} run {key}"
            break

    if e2e_cmd is None:
        exec_prefix = {
            "pnpm": "pnpm exec",
            "yarn": "yarn",
            "bun": "bunx",
        }.get(package_manager, "npx")
        e2e_cmd = f"{exec_prefix} {default_subcmd}"

    return e2e_runner, e2e_cmd


_PW_LAUNCH_RE = re.compile(r"\b(chromium|firefox|webkit)\s*\.\s*launch")
_PW_BROWSER_NAME_RE = re.compile(r"browserName\s*:\s*['\"`](chromium|firefox|webkit)['\"`]")
_PW_CHANNEL_RE = re.compile(r"channel\s*:\s*['\"`]((?:chrome|msedge)(?:-beta|-dev|-canary)?|chromium)['\"`]")
_PW_DEVICE_RE = re.compile(r"devices\s*\[\s*['\"`]([^'\"`]+)['\"`]\s*\]")
_SCRIPT_FILE_RE = re.compile(r"(?:^|[\s=])((?:\./)?[\w@][\w@./-]*\.(?:mjs|cjs|js|mts|cts|ts))(?=$|[\s;&|)])")
_PW_BROWSER_ORDER = (
    "chromium",
    "chrome",
    "chrome-beta",
    "chrome-dev",
    "chrome-canary",
    "msedge",
    "msedge-beta",
    "msedge-dev",
    "msedge-canary",
    "firefox",
    "webkit",
)


def _strip_js_comments(text: str) -> str:
    """
    JavaScript/TypeScript source without `//` and `/* */` comments, keeping string literals
    (so `'http://localhost'` survives). Playwright configs often keep the default projects
    commented out, and those browsers aren't launched.
    """
    out: list[str] = []
    i, n = 0, len(text)
    quote: str | None = None
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"`":
            quote = ch
            out.append(ch)
            i += 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end == -1 else end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _device_browser(device: str) -> str:
    """Playwright device descriptor name -> the browser it runs on."""
    lowered = device.lower()
    if "firefox" in lowered:
        return "firefox"
    if "safari" in lowered or "iphone" in lowered or "ipad" in lowered:
        return "webkit"
    if "edge" in lowered:
        return "msedge"
    return "chromium"


def _detect_playwright_browsers(
    indexer: RepoIndexer, base_dir: str, scripts: dict[str, Any], e2e_cmd: str | None
) -> list[str]:
    """
    Browsers the Playwright tests launch, read from playwright.config.* and from the files the
    E2E script runs (`node e2e/check.mjs`). Empty when nothing names a browser, so CI keeps
    installing every default browser.
    """
    sources = [_join(base_dir, f"playwright.config.{ext}") for ext in ("ts", "js", "mts", "mjs", "cts", "cjs")]
    script_key = e2e_cmd.rsplit(" ", 1)[-1] if e2e_cmd and " run " in f" {e2e_cmd} " else None
    script_val = scripts.get(script_key) if script_key else None
    if isinstance(script_val, str):
        for match in _SCRIPT_FILE_RE.finditer(script_val):
            sources.append(_join(base_dir, match.group(1).removeprefix("./")))

    named: set[str] = set()
    launched: set[str] = set()
    channels: set[str] = set()
    for path in sources:
        if not indexer.has_file(path):
            continue
        text = _strip_js_comments(indexer.read_text(path) or "")
        named.update(_PW_BROWSER_NAME_RE.findall(text))
        named.update(_device_browser(d) for d in _PW_DEVICE_RE.findall(text))
        launched.update(_PW_LAUNCH_RE.findall(text))
        channels.update(_PW_CHANNEL_RE.findall(text))

    browsers = named | channels
    # `chromium.launch({ channel: 'chrome' })` runs branded Chrome, not Playwright's Chromium.
    branded = {c for c in channels if c != "chromium"}
    browsers |= {b for b in launched if not (b == "chromium" and branded)}
    return [b for b in _PW_BROWSER_ORDER if b in browsers]


_VITEST_BROWSER_BLOCK_RE = re.compile(r"\bbrowser\s*:\s*\{")
_VITEST_BROWSER_NAME_RE = re.compile(r"\b(?:browser|name)\s*:\s*['\"`](chromium|firefox|webkit)['\"`]")
_VITEST_BROWSER_FLAG_RE = re.compile(r"--browser(?:\.enabled)?(?=[\s=]|$)(?!=false\b)(?:=(chromium|firefox|webkit)\b)?")


def _braced_block(text: str, start: int) -> str:
    """The `{...}` block that opens at `start`, or the rest of the text when it never closes."""
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return text[start:]


def _detect_vitest_browsers(indexer: RepoIndexer, base_dir: str, test_script: str) -> list[str] | None:
    """
    Browsers that Vitest's browser mode launches through Playwright, read from the Vitest config
    and the test script. None when the tests launch none; empty when nothing names a browser.
    """
    flag = _VITEST_BROWSER_FLAG_RE.search(test_script)
    browsers = {flag[1]} if flag and flag[1] else set()
    uses_playwright = bool(flag) and "playwright" in test_script
    for stem in ("vitest.config", "vite.config", "vitest.workspace"):
        for ext in ("ts", "js", "mts", "mjs", "cts", "cjs"):
            path = _join(base_dir, f"{stem}.{ext}")
            if not indexer.has_file(path):
                continue
            text = _strip_js_comments(indexer.read_text(path) or "")
            for match in _VITEST_BROWSER_BLOCK_RE.finditer(text):
                block = _braced_block(text, match.end() - 1)
                if "playwright" in block and (flag or re.search(r"\benabled\s*:\s*true\b", block)):
                    uses_playwright = True
                    browsers.update(_VITEST_BROWSER_NAME_RE.findall(block))
    return [b for b in _PW_BROWSER_ORDER if b in browsers] if uses_playwright else None


_NG_TEST_RE = re.compile(r"(?:npx\s+)?ng\s+test(?P<args>(?:\s+[\w@./:=,-]+)*)")
_KARMA_BUILDER_RE = re.compile(r"""["']@angular(?:-devkit/build-angular|/build):karma["']""")


def _karma_ci_flags(indexer: RepoIndexer, base_dir: str, deps: dict[str, Any], scripts: dict[str, Any]) -> str | None:
    """
    Flags that make Angular's `ng test` finish in CI, or None when it isn't a plain Karma run.

    Karma keeps watching for changes until the job times out, and its default Chrome needs a display.
    """
    script = scripts.get("test")
    match = _NG_TEST_RE.fullmatch(script.strip()) if isinstance(script, str) else None
    if not match or not _KARMA_BUILDER_RE.search(indexer.read_text(_join(base_dir, "angular.json")) or ""):
        return None
    args = match["args"]
    karma_config = _strip_js_comments(indexer.read_text(_join(base_dir, "karma.conf.js")) or "")
    flags = []
    if "watch" not in args:
        flags.append("--watch=false")
    if (
        "--browsers" not in args
        and "karma-chrome-launcher" in deps
        and not re.search(r"Headless|customLaunchers", karma_config)
    ):
        flags.append("--browsers=ChromeHeadless")
    return " ".join(flags) or None


# Match module loads before skipping other string literals (including quoted code examples).
_NODE_TEST_IMPORT = re.compile(
    r"""
    (?P<load>
        (?<![\w$.])
        (?:
            (?:require|import) \s* \( \s* (?:'node:test'|"node:test") \s* \)
          | import\b \s*
            (?:
                (?:[\w$]+\s*,\s*)? (?:[\w$]+|\{[^}]*\}|\*\s+as\s+[\w$]+) \s* from\b \s*
            )?
            (?:'node:test'|"node:test")
        )
    )
    | (?P<quote>['"`]) (?:\\.|(?! (?P=quote)) [^\\])* (?P=quote)
    """,
    re.VERBOSE | re.DOTALL,
)


def _standalone_node_test(indexer: RepoIndexer) -> str | None:
    """Find explicit node:test use in a file that plain node --test discovers."""
    for path in indexer.files:
        if not path.endswith((".js", ".mjs", ".cjs")):
            continue
        parts = path.split("/")
        if "node_modules" in parts or "fixtures" in parts or "__fixtures__" in parts:
            continue
        # node --test skips dotfiles and hidden folders such as .github/scripts.
        if any(part.startswith(".") for part in parts):
            continue
        stem = parts[-1].rsplit(".", 1)[0]
        if "test" not in parts[:-1] and not re.fullmatch(r"test|test-.+|.+[._-]test", stem):
            continue
        source = indexer.read_text(path) or ""
        if "node:test" in source and any(m["load"] for m in _NODE_TEST_IMPORT.finditer(_strip_js_comments(source))):
            return path
    return None


class NodeDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "Node"

    def detect(self, indexer: RepoIndexer) -> bool:
        if any(indexer.has_file(f) for f in _ROOT_INDICATORS):
            return True
        return bool(discover_monorepo_topology(indexer).packages_by_lang.get("node") or _standalone_node_test(indexer))

    def _analyze_node_dir(
        self,
        indexer: RepoIndexer,
        context: ProjectContext,
        base_dir: str,
        root_pm: str = "npm",
        root_version: str = DEFAULT_NODE_VERSION,
        root_lockfile: str | None = None,
        *,
        builtin_test: str | None = None,
        root_version_source: str = "default",
        root_install_cmd: str | None = None,
        exclude_dirs: Sequence[str] = (),
        add_language_ctx: bool = True,
        add_monorepo_pkg: bool | None = None,
        is_workspace_root: bool | None = None,
    ) -> LanguageContext:
        pkg_scope = None if base_dir == "." else base_dir
        scope_label = f" in {base_dir}" if base_dir != "." else ""

        # 1. Determine Node Version
        node_version = DEFAULT_NODE_VERSION
        version_source = "default"

        for fname in (".nvmrc", ".node-version", ".tool-versions"):
            path = _join(base_dir, fname)
            if not indexer.has_file(path):
                continue
            content = indexer.read_text(path) or ""
            parsed_version = _tool_versions_node(content) if fname == ".tool-versions" else _parse_node_version(content)
            if parsed_version:
                node_version = parsed_version
                version_source = fname
                break

        # 2. Parse package.json
        pkg_data: dict[str, Any] = {}
        pkg_json_path = _join(base_dir, "package.json")
        if indexer.has_file(pkg_json_path):
            try:
                content = indexer.read_text(pkg_json_path) or "{}"
                parsed = json.loads(content)
                if isinstance(parsed, dict):
                    pkg_data = parsed
            except Exception as e:
                pkg_data = {}
                context.add_warning(
                    f"Could not parse {pkg_json_path} ({e}); scripts, engines and "
                    "dependencies in it were ignored, so generated CI may be incomplete."
                )

        engines_raw = pkg_data.get("engines")
        node_engine = engines_raw.get("node") if isinstance(engines_raw, dict) else None
        matrix_versions = _extract_engines_node_matrix(node_engine)

        version_range: str | None = None
        if version_source == "default":
            if matrix_versions:
                node_version = matrix_versions[-1]
                version_source = "package.json (engines)"
                version_range = str(node_engine)
            elif base_dir != "." and root_version_source in _ROOT_VERSION_FILES:
                # A version file at the workspace root (.nvmrc, .tool-versions)
                # names the toolchain every package runs on; a package's own
                # engines range only says which versions it accepts.
                node_version = root_version
                version_source = root_version_source
                if node_engine:
                    version_range = str(node_engine)
            elif node_engine and (engine_version := _node_version_for_engines(str(node_engine))) is not None:
                node_version = engine_version
                version_source = "package.json (engines)"
                version_range = str(node_engine)
            elif (netlify_version := _netlify_node_version(indexer, base_dir)) is not None:
                node_version = netlify_version
                version_source = "netlify.toml"
            elif base_dir != "." and root_version_source != "default":
                node_version = root_version
                version_source = root_version_source

        context.add_explain(f"Detected Node.js {node_version}{scope_label} (via {version_source})")
        if matrix_versions:
            context.add_explain(f"Detected Node.js matrix versions{scope_label}: {matrix_versions}")

        # 3. Determine Package Manager, install command, and cache_dependency_path
        local_lock = _detect_node_lockfile(indexer, base_dir)
        cache_dependency_path: str | None = None
        if builtin_test:
            package_manager = "none"
            install_cmd = ""
        elif local_lock is not None:
            package_manager, install_cmd, cache_dependency_path = local_lock
            context.add_explain(f"Detected Package Manager: {package_manager} (via {cache_dependency_path})")
        elif base_dir != "." and root_lockfile is not None:
            package_manager = root_pm
            install_cmd = root_install_cmd or (
                "pnpm i --frozen-lockfile"
                if root_pm == "pnpm"
                else (
                    "yarn install --frozen-lockfile"
                    if root_pm == "yarn"
                    else ("bun install --frozen-lockfile" if root_pm == "bun" else "npm ci")
                )
            )
            cache_dependency_path = root_lockfile
            context.add_explain(
                f"Inherited workspace Package Manager{scope_label}: {package_manager} (via {root_lockfile})"
            )
        elif base_dir == "." and indexer.has_file("pnpm-workspace.yaml"):
            package_manager = "pnpm"
            install_cmd = "pnpm install"
            context.add_explain("Detected Package Manager: pnpm (via pnpm-workspace.yaml)")
        elif base_dir != "." and root_pm != "npm":
            package_manager = root_pm
            install_cmd = root_install_cmd or f"{root_pm} install"
        else:
            package_manager = "npm"
            install_cmd = "npm install"
            context.add_explain(f"Detected Package Manager: npm{scope_label}")

        package_manager_spec_file = _package_manager_spec_file(indexer, base_dir, pkg_data, package_manager)
        if package_manager_spec_file:
            context.add_explain(
                f"Detected pinned packageManager{scope_label}: {package_manager} (via {package_manager_spec_file})"
            )

        needs_corepack = package_manager == "yarn" and _pins_modern_yarn(indexer, package_manager_spec_file)

        # 4. Scripts: test, build, lint
        raw_scripts = pkg_data.get("scripts", {})
        scripts = raw_scripts if isinstance(raw_scripts, dict) else {}

        test_cmd: str | None = None
        if "test" in scripts and isinstance(scripts["test"], str):
            test_val = scripts["test"]
            if _PLACEHOLDER_TEST_RE.fullmatch(test_val.strip()):
                context.add_explain(
                    f"Skipping the test script{scope_label}: '{test_val}' always fails (via {pkg_json_path})"
                )
            elif "no test specified" not in test_val.lower():
                # `bun test` is Bun's own test runner, not the package.json script.
                test_cmd = "bun run test" if package_manager == "bun" else f"{package_manager} test"
                context.add_explain(f"Detected Test Script{scope_label}: '{test_val}' (via {pkg_json_path})")

        build_cmd: str | None = None
        if "build" in scripts:
            build_cmd = f"{package_manager} run build" if package_manager != "npm" else "npm run build"
            context.add_explain(f"Detected Build Script{scope_label}: 'build' (via {pkg_json_path})")

        lint_cmd: str | None = None
        if "lint" in scripts:
            lint_cmd = f"{package_manager} run lint" if package_manager != "npm" else "npm run lint"
            context.add_explain(f"Detected Linter Script{scope_label}: 'lint' (via {pkg_json_path})")

        # 5. Framework Detection & Backing Services
        raw_deps = pkg_data.get("dependencies", {})
        raw_dev_deps = pkg_data.get("devDependencies", {})
        deps: dict[str, Any] = {
            **(raw_deps if isinstance(raw_deps, dict) else {}),
            **(raw_dev_deps if isinstance(raw_dev_deps, dict) else {}),
        }
        framework: str | None = None

        if "next" in deps:
            framework = "Next.js"
        elif "nuxt" in deps:
            framework = "Nuxt"
        elif "@remix-run/react" in deps or "@remix-run/node" in deps:
            framework = "Remix"
        elif "vite" in deps:
            framework = "Vite"
        elif "express" in deps:
            framework = "Express"
        elif "@nestjs/core" in deps:
            framework = "NestJS"
        elif "astro" in deps:
            framework = "Astro"
        elif "@sveltejs/kit" in deps:
            framework = "SvelteKit"

        if framework:
            context.add_explain(f"Detected Framework{scope_label}: {framework}")

        active_deps = {k: v for k, v in deps.items() if k not in NODE_MOCK_SERVICES}
        svc_source = "package.json dependencies" if base_dir == "." else f"{base_dir}/package.json dependencies"

        has_orm_or_pg_mock = any(k in deps for k in ["typeorm", "prisma", "@prisma/client", "pg-mem", *SQLITE_ADAPTERS])
        if _has_real_postgres_adapter(indexer, active_deps, base_dir, exclude_dirs):
            if not any(s.name == "postgres" and s.package_path == pkg_scope for s in context.services):
                pg_user, pg_password, pg_db = _extract_pg_credentials(context, indexer=indexer)
                context.services.append(
                    ServiceRequirement(
                        name="postgres",
                        image="postgres:16-alpine",
                        ports=[5432],
                        env={
                            "POSTGRES_USER": pg_user,
                            "POSTGRES_PASSWORD": pg_password,
                            "POSTGRES_DB": pg_db,
                        },
                        source_file=svc_source,
                        package_path=pkg_scope,
                    )
                )
                context.add_explain(f"Inferred Backing Service{scope_label}: PostgreSQL 16 (via node pg/prisma)")
        elif has_orm_or_pg_mock:
            context.add_explain(
                f"Skipped PostgreSQL inference{scope_label}: no real postgres adapter detected (mock or non-postgres datasource)"
            )

        redis_mocks_found = [k for k in deps if k in {"redis-mock", "ioredis-mock"}]
        if any(k in active_deps for k in ["redis", "ioredis"]):
            if not any(s.name == "redis" and s.package_path == pkg_scope for s in context.services):
                context.services.append(
                    ServiceRequirement(
                        name="redis",
                        image="redis:7-alpine",
                        ports=[6379],
                        env={},
                        source_file=svc_source,
                        package_path=pkg_scope,
                    )
                )
                context.add_explain(f"Inferred Backing Service{scope_label}: Redis 7 (via node redis/ioredis)")
        elif redis_mocks_found:
            context.add_explain(
                f"Filtered mock dependency '{', '.join(redis_mocks_found)}' from backing services{scope_label}"
            )

        if any(k in active_deps for k in ["mongodb", "mongoose"]):
            if not any(s.name == "mongodb" and s.package_path == pkg_scope for s in context.services):
                context.services.append(
                    ServiceRequirement(
                        name="mongodb",
                        image="mongo:6",
                        ports=[27017],
                        env={},
                        source_file=svc_source,
                        package_path=pkg_scope,
                    )
                )
                context.add_explain(f"Inferred Backing Service{scope_label}: MongoDB 6 (via mongoose/mongodb)")

        unit_test_runner = _detect_node_unit_runner(indexer, base_dir, deps, scripts)
        if builtin_test:
            test_cmd = "node --test"
            unit_test_runner = "node:test"
            context.add_explain(f"Detected node:test in {builtin_test}: running node --test without a package install")
        elif unit_test_runner:
            context.add_explain(f"Detected Unit Test Runner{scope_label}: {unit_test_runner}")

        karma_flags = _karma_ci_flags(indexer, base_dir, deps, scripts) if test_cmd else None
        if karma_flags:
            test_cmd = f"{test_cmd}{' --' if package_manager == 'npm' else ''} {karma_flags}"
            context.add_explain(f"Karma watches for changes by default{scope_label}: CI runs it with {karma_flags}")

        e2e_test_runner, e2e_cmd = _detect_node_e2e_runner(
            indexer, base_dir, deps, scripts, package_manager, exclude_dirs
        )
        if e2e_test_runner:
            context.add_explain(f"Detected E2E Test Runner{scope_label}: {e2e_test_runner} ({e2e_cmd})")
        test_script = scripts.get("test")
        if (
            test_cmd
            and e2e_test_runner
            and e2e_cmd
            and isinstance(test_script, str)
            and re.search(rf"(?:^|\s){e2e_test_runner}\s+(?:test|run)\b", test_script.lower())
        ):
            # The `test` script runs the E2E suite (FastAPI template: `bunx playwright test`). The
            # unit-test job has no browsers, so the E2E job runs it instead.
            if any(op in test_script for op in ("&&", "||", ";", "|")) or not any(
                isinstance(scripts.get(key), str) and scripts[key].strip() for key in _E2E_SCRIPT_KEYS[e2e_test_runner]
            ):
                e2e_cmd = test_cmd
            context.add_explain(
                f"The test script{scope_label} runs {e2e_test_runner}: it runs in the E2E job, which "
                "sets up browsers, instead of the unit-test step"
            )
            test_cmd = None
        playwright_browsers = (
            _detect_playwright_browsers(indexer, base_dir, scripts, e2e_cmd) if e2e_test_runner == "playwright" else []
        )
        unit_test_browsers = (
            _detect_vitest_browsers(indexer, base_dir, test_script if isinstance(test_script, str) else "")
            if test_cmd and unit_test_runner == "vitest"
            else None
        )
        if unit_test_browsers is not None:
            context.add_explain(
                f"Vitest's browser mode{scope_label} launches Playwright browsers: the test job installs "
                f"{', '.join(unit_test_browsers) or 'them'}"
            )
        run_scripts = [
            scripts[kind]
            for kind, cmd in (("test", test_cmd), ("build", build_cmd), ("lint", lint_cmd))
            if cmd and isinstance(scripts.get(kind), str)
        ]
        extra_runtimes = _script_runtimes(indexer, base_dir, pkg_data, package_manager, run_scripts)
        for runtime, version_file in extra_runtimes.items():
            via = f" (version from {version_file})" if version_file else ""
            context.add_explain(f"Scripts{scope_label} call {runtime}: the job sets it up{via}")
        if playwright_browsers:
            context.add_explain(f"Detected Playwright browsers{scope_label}: {', '.join(playwright_browsers)}")

        lang_ctx = LanguageContext(
            language="node",
            runtime_version=node_version,
            version_source=version_source,
            version_range=version_range,
            package_manager=package_manager,
            install_cmd=install_cmd,
            build_cmd=build_cmd,
            test_cmd=test_cmd,
            lint_cmd=lint_cmd,
            unit_test_runner=unit_test_runner,
            e2e_test_runner=e2e_test_runner,
            e2e_cmd=e2e_cmd,
            playwright_browsers=playwright_browsers,
            unit_test_browsers=unit_test_browsers,
            working_dir=base_dir,
            framework=framework,
            confidence=0.95,
            matrix_versions=list(matrix_versions),
            cache_dependency_path=cache_dependency_path,
            package_manager_spec_file=package_manager_spec_file,
            needs_corepack=needs_corepack,
            is_workspace_root=is_workspace_root,
            extra_runtimes=extra_runtimes,
        )

        if add_language_ctx:
            context.languages.append(lang_ctx)

        should_add_pkg = add_monorepo_pkg if add_monorepo_pkg is not None else (base_dir != ".")
        if should_add_pkg:
            context.monorepo_packages.append(
                MonorepoPackage(
                    name=base_dir,
                    path=base_dir,
                    language="node",
                    package_manager=package_manager,
                    runtime_version=node_version,
                    version_source=version_source,
                    version_range=version_range,
                    install_cmd=install_cmd,
                    build_cmd=build_cmd,
                    test_cmd=test_cmd,
                    lint_cmd=lint_cmd,
                    unit_test_runner=unit_test_runner,
                    e2e_test_runner=e2e_test_runner,
                    e2e_cmd=e2e_cmd,
                    playwright_browsers=playwright_browsers,
                    unit_test_browsers=unit_test_browsers,
                    framework=framework,
                    cache_dependency_path=cache_dependency_path,
                    package_manager_spec_file=package_manager_spec_file,
                    needs_corepack=needs_corepack,
                    matrix_versions=list(matrix_versions),
                    extra_runtimes=dict(extra_runtimes),
                )
            )

        return lang_ctx

    def analyze(self, indexer: RepoIndexer, context: ProjectContext) -> None:
        context.add_explain("Analyzing Node.js / JavaScript / TypeScript ecosystem...")

        root_pkg_data: dict[str, Any] = {}
        if indexer.has_file("package.json"):
            try:
                parsed = json.loads(indexer.read_text("package.json") or "{}")
                if isinstance(parsed, dict):
                    root_pkg_data = parsed
            except Exception:
                root_pkg_data = {}

        has_ws_marker = False
        if indexer.has_file("pnpm-workspace.yaml"):
            has_ws_marker = True
            context.is_monorepo = True
            context.add_explain("Detected Monorepo Topology: pnpm-workspace.yaml")
        elif indexer.has_file("turbo.json"):
            has_ws_marker = True
            context.is_monorepo = True
            context.add_explain("Detected Monorepo Topology: Turborepo (turbo.json)")
        elif indexer.has_file("nx.json"):
            has_ws_marker = True
            context.is_monorepo = True
            context.add_explain("Detected Monorepo Topology: Nx (nx.json)")
        elif isinstance(root_pkg_data.get("workspaces"), (list, dict)):
            has_ws_marker = True
            context.is_monorepo = True
            context.add_explain("Detected Monorepo Topology: npm/yarn workspaces")

        topo = discover_monorepo_topology(indexer)
        node_sub_dirs = topo.packages_by_lang.get("node", [])
        if topo.is_monorepo:
            context.is_monorepo = True

        has_root_indicators = any(indexer.has_file(f) for f in _ROOT_INDICATORS)

        builtin_test = None if node_sub_dirs or indexer.has_file("package.json") else _standalone_node_test(indexer)
        if has_root_indicators or builtin_test:
            is_ws_root = bool(has_ws_marker and len(node_sub_dirs) > 0)
            first_member = len(context.monorepo_packages)
            root_ctx = self._analyze_node_dir(
                indexer,
                context,
                ".",
                builtin_test=builtin_test,
                exclude_dirs=node_sub_dirs,
                add_language_ctx=True,
                add_monorepo_pkg=False,
                is_workspace_root=is_ws_root,
            )
            for sub_dir in node_sub_dirs:
                self._analyze_node_dir(
                    indexer,
                    context,
                    sub_dir,
                    root_pm=root_ctx.package_manager,
                    root_version=root_ctx.runtime_version,
                    root_lockfile=root_ctx.cache_dependency_path,
                    root_version_source=root_ctx.version_source,
                    root_install_cmd=root_ctx.install_cmd,
                    add_language_ctx=False,
                    add_monorepo_pkg=True,
                )
            if is_ws_root:
                self._shape_workspace(indexer, context, root_ctx, first_member)
                _add_workspace_dep_builds(indexer, context, root_ctx.package_manager, node_sub_dirs, first_member)
        else:
            for idx, sub_dir in enumerate(node_sub_dirs):
                self._analyze_node_dir(
                    indexer,
                    context,
                    sub_dir,
                    add_language_ctx=(idx == 0),
                    add_monorepo_pkg=True,
                    is_workspace_root=None,
                )

    def _shape_workspace(
        self,
        indexer: RepoIndexer,
        context: ProjectContext,
        root_ctx: LanguageContext,
        first_member: int,
    ) -> None:
        """
        Decide which jobs a Node workspace gets.

        Test fixtures and packages with no test, build or lint script get no job. A large
        workspace gets one root job that runs each script across the packages; a smaller one
        keeps a job per package, plus a root job when the root package has scripts of its own
        (a library at the root of its own workspace, as in Hono).
        """
        members: list[MonorepoPackage] = []
        fixtures: list[str] = []
        idle: list[str] = []
        for pkg in context.monorepo_packages[first_member:]:
            if pkg.language != "node":
                continue
            if _is_fixture_package(indexer, pkg.path):
                fixtures.append(pkg.path)
            elif not (pkg.test_cmd or pkg.build_cmd or pkg.lint_cmd or pkg.e2e_cmd):
                idle.append(pkg.path)
            else:
                members.append(pkg)
        dropped = set(fixtures) | set(idle)
        if dropped:
            context.monorepo_packages = [
                p
                for i, p in enumerate(context.monorepo_packages)
                if i < first_member or p.language != "node" or p.path not in dropped
            ]
        if fixtures:
            context.add_explain(
                f"Skipped {len(fixtures)} private test fixture or playground package(s), e.g. {fixtures[0]}"
            )
        if idle:
            context.add_explain(f"Skipped {len(idle)} package(s) with no test, build or lint script, e.g. {idle[0]}")
        if not members:
            return

        root = Path(indexer.root)
        pm = root_ctx.package_manager
        own_cmds = {kind: getattr(root_ctx, f"{kind}_cmd") for kind in _SCRIPT_KINDS}
        orchestrated = {
            kind for kind, cmd in own_cmds.items() if cmd and WorkspaceCoverage.delegates_to_members(root, cmd)
        }

        if len(members) > WORKSPACE_JOB_THRESHOLD:
            root_cmds = _workspace_commands(pm, members, own_cmds, orchestrated)
            if root_cmds is not None:
                in_root = [p for p in members if not p.e2e_cmd]
                for pkg in in_root:
                    pkg.in_root_job = True
                root_ctx.test_cmd = root_cmds["test"]
                root_ctx.build_cmd = root_cmds["build"]
                root_ctx.lint_cmd = root_cmds["lint"]
                root_ctx.runs_workspace = True
                context.add_explain(
                    f"Workspace has {len(members)} packages: one root job runs their scripts "
                    f"({', '.join(c for c in root_cmds.values() if c)})"
                )
                return
            context.add_explain(
                f"Workspace has {len(members)} packages, but {pm} has no command that runs a script in "
                "every package and the root scripts don't orchestrate them; keeping a job per package"
            )

        own = [kind for kind, cmd in own_cmds.items() if cmd and kind not in orchestrated]
        if own:
            # The root is a package too: test it, but leave the members to their own jobs.
            for kind in orchestrated:
                setattr(root_ctx, f"{kind}_cmd", None)
            root_ctx.is_workspace_root = False
            context.add_explain(
                f"Workspace root has its own {', '.join(own)} script(s): it gets a job alongside the packages"
            )


_DEP_FIELDS = ("dependencies", "devDependencies", "optionalDependencies")


def _workspace_dep_build_cmd(pm: str, pkg_name: str, deps: Sequence[tuple[str, str]]) -> str | None:
    """
    The command that builds `deps` ((name, path) in build order) before `pkg_name` is tested,
    run from the repository root. pnpm finds and orders them itself.
    """
    if not deps:
        return None
    if pm == "pnpm":
        return f'pnpm --filter "{pkg_name}^..." run build'
    if pm == "yarn":
        return " && ".join(f"yarn workspace {name} run build" for name, _ in deps)
    if pm == "bun":
        return " && ".join(f"bun --cwd {path} run build" for _, path in deps)
    return " && ".join(f"npm run build -w {path}" for _, path in deps)


def _add_workspace_dep_builds(
    indexer: RepoIndexer,
    context: ProjectContext,
    pm: str,
    node_dirs: Sequence[str],
    first_member: int,
) -> None:
    """
    Give each package with a job of its own a step that builds the workspace packages it
    imports, when any of them (or what they import) has a `build` script.

    A workspace package's `main` / `exports` usually point at build output (Hono's adapters
    import the root `hono`, whose exports are in `dist/`), so testing a package before its
    workspace dependencies are built fails with "Cannot find module". pnpm resolves only
    `workspace:` specs to workspace packages; npm, yarn and bun link any dependency whose name
    a workspace package has.
    """
    manifests: dict[str, tuple[str, list[str], bool]] = {}  # name -> (path, workspace deps, has build)
    raw: dict[str, dict[str, Any]] = {}
    for path in [".", *node_dirs]:
        try:
            data = json.loads(indexer.read_text(_join(path, "package.json")) or "{}")
        except ValueError:
            continue
        name = data.get("name") if isinstance(data, dict) else None
        if isinstance(name, str) and name and name not in raw:
            raw[name] = {"path": path, "data": data}
    for name, entry in raw.items():
        data = entry["data"]
        deps: list[str] = []
        for field in _DEP_FIELDS:
            section = data.get(field)
            if not isinstance(section, dict):
                continue
            for dep, spec in section.items():
                if dep == name or dep not in raw or dep in deps:
                    continue
                if pm == "pnpm" and not str(spec).startswith("workspace:"):
                    continue
                deps.append(dep)
        scripts = data.get("scripts")
        has_build = isinstance(scripts, dict) and isinstance(scripts.get("build"), str)
        manifests[name] = (entry["path"], deps, has_build)

    by_path = {path: name for name, (path, _, _) in manifests.items()}

    def build_order(name: str) -> list[str]:
        order: list[str] = []
        seen = {name}

        def visit(dep: str) -> None:
            if dep in seen:
                return
            seen.add(dep)
            for sub in manifests[dep][1]:
                visit(sub)
            order.append(dep)

        for dep in manifests[name][1]:
            visit(dep)
        return [dep for dep in order if manifests[dep][2]]

    for pkg in context.monorepo_packages[first_member:]:
        if pkg.language != "node" or pkg.in_root_job or pkg.path not in by_path:
            continue
        name = by_path[pkg.path]
        deps = build_order(name)
        pkg.deps_build_cmd = _workspace_dep_build_cmd(pm, name, [(dep, manifests[dep][0]) for dep in deps])
        if pkg.deps_build_cmd:
            context.add_explain(
                f"{pkg.path} imports workspace package(s) with a build script ({', '.join(deps)}): "
                "its job builds them first"
            )


def _is_fixture_package(indexer: RepoIndexer, path: str) -> bool:
    """A package under node_modules/, or a private one in a fixture or playground directory."""
    parts = path.split("/")
    if "node_modules" in parts:
        return True
    if not any(part.lower() in _FIXTURE_DIRS for part in parts):
        return False
    try:
        data = json.loads(indexer.read_text(_join(path, "package.json")) or "{}")
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("private") is True


def _workspace_commands(
    pm: str,
    members: Sequence[MonorepoPackage],
    own_cmds: dict[str, str | None],
    orchestrated: set[str],
) -> dict[str, str | None] | None:
    """
    Root commands that run each script kind across the workspace, or None when the package
    manager can't. pnpm and npm skip packages without the script (`--if-present`) and add the
    root's own script with `--include-workspace-root`; yarn and bun rely on root scripts that
    already orchestrate the workspace (turbo, nx, `yarn workspaces foreach`).
    """
    cmds: dict[str, str | None] = {}
    for kind in _SCRIPT_KINDS:
        root_cmd = own_cmds.get(kind)
        if not any(getattr(p, f"{kind}_cmd") for p in members):
            cmds[kind] = root_cmd
            continue
        include_root = " --include-workspace-root" if root_cmd and kind not in orchestrated else ""
        if pm == "pnpm":
            cmds[kind] = f"pnpm -r --if-present{include_root} run {kind}"
        elif pm == "npm":
            cmds[kind] = f"npm run {kind} --workspaces --if-present{include_root}"
        elif root_cmd and kind in orchestrated:
            cmds[kind] = root_cmd
        else:
            return None
    return cmds
