"""
Generated CI that failed when it ran on GitHub Actions (2026-12-10): `go test -cover` breaking
tests that run built binaries (cli/cli), clippy made fatal in a project that never runs it
(ripgrep), workspace packages tested before the workspace packages they import were built (Hono),
Playwright run without browsers (FastAPI template), Kubernetes YAML the repository's formatter
rejects (bakerydemo) and `.env.example` placeholders copied into the build (Vercel Commerce).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from heurix.cli import app
from heurix.core.yamlstyle import prefer_double_quotes
from heurix.detectors import analyze_repository
from heurix.detectors.node_detector import _workspace_dep_build_cmd
from heurix.synthesizers.github_actions import GitHubActionsSynthesizer


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _ci(root: Path) -> dict[str, Any]:
    context = analyze_repository(root)
    rendered = GitHubActionsSynthesizer().synthesize(context)[".github/workflows/ci.yml"]
    return YAML(typ="safe").load(rendered)


def _runs(doc: dict[str, Any], job: str | None = None) -> list[str]:
    """The `run` commands of `job`, or of the only job."""
    jobs = doc["jobs"]
    if job is None:
        (job,) = jobs
    return [s["run"] for s in jobs[job]["steps"] if "run" in s]


# --- F1 · cli/cli: `go test -cover` --------------------------------------------------------------


def test_cli_go_tests_run_without_cover(tmp_path: Path):
    # With -cover, binaries the tests build print "GOCOVERDIR not set" on stderr, failing every
    # test that compares a subprocess's stderr (about 25 in cli/cli).
    root = _write(tmp_path, {"go.mod": "module github.com/cli/cli/v2\n\ngo 1.25\n", "main.go": "package main\n"})
    runs = _runs(_ci(root))
    assert "go test -v -race ./..." in runs
    assert not any("-cover" in run for run in runs)


# --- F2 · ripgrep: clippy with `-D warnings` in a project that doesn't run clippy ----------------

RIPGREP = {
    "Cargo.toml": '[package]\nname = "ripgrep"\nversion = "14.1.1"\n\n[workspace]\nmembers = ["crates/*"]\n',
    "Cargo.lock": "",
    "src/main.rs": "fn main() {}\n",
    "crates/core/Cargo.toml": '[package]\nname = "grep-core"\nversion = "0.1.0"\n',
    "crates/core/src/lib.rs": "",
    # ripgrep's CI runs rustfmt but never clippy.
    ".github/workflows/ci.yml": (
        "name: ci\non: [push]\njobs:\n  rustfmt:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: actions/checkout@v4\n      - run: cargo fmt --all --check\n"
    ),
}

AXUM_CI = (
    "name: CI\non: [push]\njobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n"
    "      - uses: actions/checkout@v4\n      - name: clippy\n"
    "        run: cargo clippy --workspace --all-targets --all-features -- -D warnings\n"
)


def test_ripgrep_gets_no_clippy_step(tmp_path: Path):
    root = _write(tmp_path / "ripgrep", RIPGREP)
    context = analyze_repository(root)
    assert context.get_language("rust").lint_cmd is None
    assert any("Skipping clippy" in line for line in context.explain_log)
    runs = _runs(_ci(root))
    assert runs == ["cargo test --workspace --verbose"]


def test_axum_keeps_fatal_clippy(tmp_path: Path):
    # Axum runs clippy with `-D warnings` in its own CI, so the generated job does too.
    root = _write(tmp_path / "axum", {**RIPGREP, ".github/workflows/lint.yml": AXUM_CI})
    context = analyze_repository(root)
    assert any("clippy (via .github/workflows/lint.yml)" in line for line in context.explain_log)
    assert "cargo clippy --workspace --all-targets -- -D warnings" in _runs(_ci(root))


@pytest.mark.parametrize(
    "files",
    [
        {"clippy.toml": "msrv = '1.75'\n"},
        {".clippy.toml": "avoid-breaking-exported-api = false\n"},
        {"Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\n\n[lints.clippy]\nall = "deny"\n'},
    ],
    ids=["clippy.toml", ".clippy.toml", "lints.clippy"],
)
def test_clippy_config_keeps_fatal_clippy(tmp_path: Path, files: dict[str, str]):
    root = _write(tmp_path, {"Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\n', "src/main.rs": "", **files})
    assert "cargo clippy -- -D warnings" in _runs(_ci(root))


def test_generated_clippy_step_does_not_count_as_the_project_running_clippy(tmp_path: Path):
    # Heurix's own `Lint code (rust)` step is in ci.yml after the first generate; it mustn't turn
    # clippy on for the second (generate must be idempotent), and re-generating removes it.
    old = (
        "# Synthesized deterministically by Heurix (hx)\nname: CI\non: [push]\njobs:\n  test:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - name: Checkout repository\n"
        "        uses: actions/checkout@v7\n      - name: Lint code (rust)\n"
        "        run: cargo clippy -- -D warnings\n      - name: Run tests (rust)\n"
        "        run: cargo test --verbose\n"
    )
    root = _write(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\n',
            "src/main.rs": "",
            ".github/workflows/ci.yml": old,
        },
    )
    assert analyze_repository(root).get_language("rust").lint_cmd is None
    res = CliRunner().invoke(app, ["generate", "--path", str(root), "--yes", "--no-explain", "--no-k8s"])
    assert res.exit_code == 0, res.stdout
    assert "Lint code (rust)" in res.stdout and "removed" in res.stdout
    doc = YAML(typ="safe").load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert not any("clippy" in run for run in _runs(doc))


# --- F3 · Hono: workspace packages tested before the packages they import were built ----------


def _pkg(name: str, scripts: dict[str, str], **extra: Any) -> str:
    return json.dumps({"name": name, "version": "1.0.0", "scripts": scripts, **extra})


HONO = {
    "pnpm-workspace.yaml": "packages:\n  - '.'\n  - 'adapters/*'\n",
    "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
    # The root `hono` package's exports point at dist/, which only `build` creates.
    "package.json": _pkg(
        "hono", {"build": "tsx ./build/build.ts", "test": "vitest"}, exports={".": {"import": "./dist/index.js"}}
    ),
    "adapters/bun/package.json": _pkg("@hono/bun", {"test": "vitest"}, devDependencies={"hono": "workspace:*"}),
    "adapters/deno/package.json": _pkg("@hono/deno", {"test": "vitest"}, devDependencies={"hono": "workspace:*"}),
}


def _job_for(doc: dict[str, Any], workdir: str) -> dict[str, Any]:
    return next(
        j for j in doc["jobs"].values() if (j.get("defaults") or {}).get("run", {}).get("working-directory") == workdir
    )


def test_hono_adapter_jobs_build_hono_first(tmp_path: Path):
    doc = _ci(_write(tmp_path, HONO))
    steps = _job_for(doc, "adapters/bun")["steps"]
    names = [s.get("name") for s in steps]
    build = steps[names.index("Build workspace dependencies")]
    assert build["run"] == 'pnpm --filter "@hono/bun^..." run build'
    assert build["working-directory"] == "."
    assert (
        names.index("Install dependencies")
        < names.index("Build workspace dependencies")
        < names.index("Run tests (node)")
    )
    # The root job tests `hono` itself, which imports no workspace package.
    root = next(j for j in doc["jobs"].values() if not j.get("defaults"))
    assert "Build workspace dependencies" not in [s.get("name") for s in root["steps"]]


def test_pnpm_registry_dependency_is_not_built(tmp_path: Path):
    # Without `workspace:`, pnpm installs the published package rather than linking the local one.
    files = {**HONO, "adapters/bun/package.json": _pkg("@hono/bun", {"test": "vitest"}, devDependencies={"hono": "^4"})}
    steps = _job_for(_ci(_write(tmp_path, files)), "adapters/bun")["steps"]
    assert "Build workspace dependencies" not in [s.get("name") for s in steps]


def test_npm_workspace_builds_dependencies_in_order(tmp_path: Path):
    # app -> ui -> core; core and ui have build scripts, `utils` (no build) is skipped.
    files = {
        "package.json": json.dumps({"name": "root", "private": True, "workspaces": ["packages/*"]}),
        "package-lock.json": "{}",
        "packages/core/package.json": _pkg("@acme/core", {"build": "tsc", "test": "vitest"}),
        "packages/utils/package.json": _pkg("@acme/utils", {"test": "vitest"}),
        "packages/ui/package.json": _pkg(
            "@acme/ui", {"build": "tsc", "test": "vitest"}, dependencies={"@acme/core": "*", "@acme/utils": "*"}
        ),
        "packages/app/package.json": _pkg("@acme/app", {"test": "vitest"}, dependencies={"@acme/ui": "^1.0.0"}),
    }
    doc = _ci(_write(tmp_path, files))
    app_steps = _job_for(doc, "packages/app")["steps"]
    build = next(s for s in app_steps if s.get("name") == "Build workspace dependencies")
    assert build["run"] == "npm run build -w packages/core && npm run build -w packages/ui"
    core_steps = _job_for(doc, "packages/core")["steps"]
    assert "Build workspace dependencies" not in [s.get("name") for s in core_steps]


def test_hono_bun_adapter_sets_up_bun(tmp_path: Path):
    # Second cloud run: the adapters found `hono`, but adapters/bun's test script is
    # `tsc -p tsconfig.json && bun test`, and the pnpm job had no Bun ("bun: not found").
    files = {
        **HONO,
        ".tool-versions": "pnpm 10.0.0\nbun  1.2.19\ndeno 2.4.5\n",
        "adapters/bun/package.json": _pkg(
            "@hono/bun", {"test": "tsc -p tsconfig.json && bun test"}, devDependencies={"hono": "workspace:*"}
        ),
    }
    doc = _ci(_write(tmp_path, files))
    steps = _job_for(doc, "adapters/bun")["steps"]
    bun = next(s for s in steps if s.get("name") == "Set up Bun")
    assert bun["uses"].startswith("oven-sh/setup-bun@")
    assert bun["with"] == {"bun-version-file": ".tool-versions"}
    names = [s.get("name") for s in steps]
    assert names.index("Set up Bun") < names.index("Run tests (node)")
    # The deno adapter's scripts don't call deno, so it gets neither.
    deno_names = [s.get("name") for s in _job_for(doc, "adapters/deno")["steps"]]
    assert "Set up Bun" not in deno_names and "Set up Deno" not in deno_names


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("tsc && bun test", ["bun"]),
        ("bunx vitest", ["bun"]),
        ("NODE_ENV=test deno test -A", ["deno"]),
        ("node scripts/bun-check.js && vitest", []),
        ("vitest --reporter=bun", []),
    ],
)
def test_script_runtime_detection(tmp_path: Path, script: str, expected: list[str]):
    root = _write(tmp_path, {"package.json": _pkg("app", {"test": script}), "package-lock.json": "{}"})
    assert list(analyze_repository(root).get_language("node").extra_runtimes) == expected


@pytest.mark.parametrize(
    ("pm", "expected"),
    [
        ("pnpm", 'pnpm --filter "@acme/app^..." run build'),
        ("yarn", "yarn workspace @acme/core run build && yarn workspace @acme/ui run build"),
        ("bun", "bun --cwd packages/core run build && bun --cwd packages/ui run build"),
        ("npm", "npm run build -w packages/core && npm run build -w packages/ui"),
    ],
)
def test_workspace_dep_build_command_per_package_manager(pm: str, expected: str):
    deps = [("@acme/core", "packages/core"), ("@acme/ui", "packages/ui")]
    assert _workspace_dep_build_cmd(pm, "@acme/app", deps) == expected
    assert _workspace_dep_build_cmd(pm, "@acme/app", []) is None


# --- F4 · FastAPI template: a `test` script that runs Playwright, in the unit-test job -----------

FASTAPI_FRONTEND = {
    "package.json": json.dumps({"name": "frontend", "private": True}),
    "bun.lock": "",
    "playwright.config.ts": "export default { projects: [{ name: 'chromium' }] }\n",
    "tests/login.spec.ts": "",
}


def _fastapi_frontend(scripts: dict[str, str]) -> dict[str, str]:
    pkg = {"name": "frontend", "scripts": scripts, "devDependencies": {"@playwright/test": "^1.50.0"}}
    return {**FASTAPI_FRONTEND, "package.json": json.dumps(pkg)}


def test_fastapi_template_playwright_test_script_runs_only_in_the_e2e_job(tmp_path: Path):
    root = _write(tmp_path, _fastapi_frontend({"build": "vite build", "test": "bunx playwright test"}))
    context = analyze_repository(root)
    node = context.get_language("node")
    assert node.test_cmd is None
    assert node.e2e_cmd == "bun run test"
    assert any("runs playwright: it runs in the E2E job" in line for line in context.explain_log)
    doc = _ci(root)
    unit = [s.get("name") for s in doc["jobs"]["test"]["steps"]] if "test" in doc["jobs"] else []
    assert "Run tests (node)" not in unit
    e2e = [
        job for job in doc["jobs"].values() if any(s.get("name") == "Install Playwright browsers" for s in job["steps"])
    ]
    assert len(e2e) == 1
    assert "bun run test" in [s.get("run") for s in e2e[0]["steps"]]


def test_named_e2e_script_wins_over_the_test_script(tmp_path: Path):
    scripts = {"test": "playwright test", "test:e2e": "playwright test --project=chromium"}
    node = analyze_repository(_write(tmp_path, _fastapi_frontend(scripts))).get_language("node")
    assert (node.test_cmd, node.e2e_cmd) == (None, "bun run test:e2e")


def test_mixed_test_script_keeps_its_unit_tests(tmp_path: Path):
    scripts = {"test": "vitest run && playwright test", "test:e2e": "playwright test"}
    doc = _ci(_write(tmp_path, _fastapi_frontend(scripts)))
    runs = [step.get("run") for job in doc["jobs"].values() for step in job["steps"]]
    assert runs.count("bun run test") == 1
    assert "bun run test:e2e" not in runs


def test_unit_test_script_stays_in_the_unit_job(tmp_path: Path):
    scripts = {"test": "vitest run", "test:e2e": "playwright test"}
    node = analyze_repository(_write(tmp_path, _fastapi_frontend(scripts))).get_language("node")
    assert (node.test_cmd, node.e2e_cmd) == ("bun run test", "bun run test:e2e")


@pytest.mark.parametrize("named_script", [False, True])
def test_regenerating_drops_the_old_playwright_unit_step(tmp_path: Path, named_script: bool):
    old = (
        "# Synthesized deterministically by Heurix (hx)\nname: CI\non: [push]\njobs:\n  test:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - name: Checkout repository\n"
        "        uses: actions/checkout@v7\n      - name: Set up Bun\n        uses: oven-sh/setup-bun@v2\n"
        "      - name: Install dependencies\n        run: bun install --frozen-lockfile\n"
        "      - name: Build (node)\n        run: bun run build\n"
        "      - name: Run tests (node)\n        run: bun run test\n"
    )
    scripts = {"build": "vite build", "test": "bunx playwright test"}
    if named_script:
        scripts["test:e2e"] = "playwright test --project=chromium"
    files = {
        **_fastapi_frontend(scripts),
        ".github/workflows/ci.yml": old,
    }
    root = _write(tmp_path, files)
    res = CliRunner().invoke(app, ["generate", "--path", str(root), "--yes", "--no-explain", "--no-k8s"])
    assert res.exit_code == 0, res.stdout
    doc = YAML(typ="safe").load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert "Run tests (node)" not in [s.get("name") for s in doc["jobs"]["test"]["steps"]]
    runs = _runs(doc, "test")
    if named_script:
        assert "bun run test" not in runs and "bun run test:e2e" in runs
        assert "Run tests (node)" in res.stdout and "removed" in res.stdout
    else:
        # The merger matches by command and renames this step in place.
        assert runs.count("bun run test") == 1
        assert "Install Playwright browsers" in [s["name"] for s in doc["jobs"]["test"]["steps"]]


def test_env_placeholders_are_explained_without_discarding_real_defaults(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            ".env.example": (
                "STORE=[your-shop].myshopify.com\nTEAM=<team>\nACCOUNT=your-account\n"
                "REGION=CHANGE_ME\nOWNER=xxx\nPORT=8080\nHOST=[::1]\nAPI_TOKEN=CHANGE_ME\n"
            )
        },
    )
    context = analyze_repository(root)
    assert context.env_vars == {"PORT": "8080", "HOST": "[::1]"}
    assert "API_TOKEN" in context.test_secrets
    assert any("Skipped placeholder for STORE" in line for line in context.explain_log)


def test_keep_node_test_when_no_browser_suite_replaces_it(tmp_path: Path):
    old = (
        "# Synthesized deterministically by Heurix (hx)\nname: CI\non: [push]\njobs:\n  test:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - name: Checkout repository\n"
        "        uses: actions/checkout@v7\n      - name: Run tests (node)\n        run: npm test\n"
    )
    root = _write(
        tmp_path,
        {
            "package.json": '{"name":"app","scripts":{"build":"vite build"}}',
            ".github/workflows/ci.yml": old,
        },
    )
    result = CliRunner().invoke(app, ["generate", "--path", str(root), "--yes", "--no-k8s"])
    assert result.exit_code == 0
    assert "run: npm test" in (root / ".github/workflows/ci.yml").read_text()


# --- F5 · Vercel Commerce / bakerydemo: generated YAML the repository's Prettier rejects ---------

COMMERCE = {
    # No Prettier config, so Prettier prefers double quotes; `test` runs `prettier --check .`.
    "package.json": json.dumps(
        {
            "private": True,
            "scripts": {"build": "next build", "test": "prettier --check --ignore-unknown ."},
            "devDependencies": {"prettier": "3.5.0", "next": "15.3.0"},
        }
    ),
    # pnpm/action-setup gets `version: '9'` from the lockfile version.
    "pnpm-lock.yaml": 'lockfileVersion: "9.0"\n',
}


def _single_quoted(text: str) -> list[str]:
    return [line for line in text.splitlines() if re.search(r":\s+'[^']*'\s*$|^\s*-\s+'[^']*'\s*$", line)]


def _generated(root: Path) -> dict[str, str]:
    res = CliRunner().invoke(app, ["generate", "--path", str(root), "--yes", "--no-explain", "--no-k8s"])
    assert res.exit_code == 0, res.stdout
    return {p: (root / p).read_text(encoding="utf-8") for p in (".github/workflows/ci.yml", ".github/dependabot.yml")}


def test_commerce_generated_yaml_uses_prettiers_double_quotes(tmp_path: Path):
    root = _write(tmp_path / "commerce", COMMERCE)
    context = analyze_repository(root)
    assert context.yaml_double_quotes == "package.json"
    files = _generated(root)
    ci = files[".github/workflows/ci.yml"]
    assert "version: '9'" not in ci and 'version: "9"' in ci
    for text in files.values():
        assert _single_quoted(text) == []
    # Expressions keep their own quotes, as Prettier does.
    assert "${{ github.event_name == 'pull_request' }}" in ci
    # A second run changes nothing.
    assert _generated(root) == files


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({".prettierrc": '{"singleQuote": true, "semi": true}'}, None),  # bakerydemo
        ({".prettierrc.yaml": "singleQuote: false\n"}, ".prettierrc.yaml"),
        ({".prettierrc": "{}"}, ".prettierrc"),
        ({"prettier.config.mjs": "export default { singleQuote: true };\n"}, None),
        ({"prettier.config.js": "module.exports = { semi: false };\n"}, None),  # can't tell
        ({".prettierrc.json": '{"overrides": [{"files": "*.yml", "options": {"singleQuote": true}}]}'}, None),
        ({".prettierrc.toml": "singleQuote = false\n"}, ".prettierrc.toml"),
    ],
    ids=["single", "yaml-false", "empty", "js-single", "js-unknown", "yaml-override", "toml"],
)
def test_prettier_quote_preference(tmp_path: Path, files: dict[str, str], expected: str | None):
    assert analyze_repository(_write(tmp_path, files)).yaml_double_quotes == expected


def test_no_prettier_keeps_single_quotes(tmp_path: Path):
    pkg = json.loads(COMMERCE["package.json"])
    del pkg["devDependencies"]["prettier"]
    root = _write(tmp_path, {**COMMERCE, "package.json": json.dumps(pkg)})
    assert analyze_repository(root).yaml_double_quotes is None
    assert "version: '9'" in _generated(root)[".github/workflows/ci.yml"]


def test_merge_converts_only_heurix_lines(tmp_path: Path):
    own = (
        "name: CI\non: [push]\njobs:\n  release:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: actions/checkout@v4\n      - run: echo hi\n        env:\n          MINE: 'kept'\n"
    )
    root = _write(tmp_path, {**COMMERCE, ".github/workflows/ci.yml": own})
    ci = _generated(root)[".github/workflows/ci.yml"]
    assert "MINE: 'kept'" in ci
    assert 'version: "9"' in ci


def test_prefer_double_quotes_leaves_block_scalars_and_escapes():
    src = (
        "a: '3.12'  # pinned\nb: [main, 'x']\nc: 'it''s'\nd: 'say \"hi\"'\n'on': x\n"
        "run: |\n  echo 'hi'\n  k: 'v'\ne: '${{ secrets.X }}'\n"
    )
    assert prefer_double_quotes(src) == (
        'a: "3.12"  # pinned\nb: [main, "x"]\nc: \'it\'\'s\'\nd: \'say "hi"\'\n"on": x\n'
        "run: |\n  echo 'hi'\n  k: 'v'\ne: \"${{ secrets.X }}\"\n"
    )


def _fullstack_files() -> dict[str, str]:
    return {
        "frontend/package.json": _pkg("frontend", {"build": "vite build", "test": "bunx playwright test"}),
        "frontend/bun.lock": "",
        "frontend/vite.config.ts": 'export default { build: {\n  outDir: "../backend/app/frontend",\n} }',
        "frontend/Dockerfile.playwright": "FROM mcr.microsoft.com/playwright\n",
        "backend/pyproject.toml": '[project]\nname="app"\nversion="1.0"\ndependencies=["fastapi","pytest","psycopg"]\n',
        "backend/uv.lock": "",
        "backend/app/main.py": 'ui = Path(__file__).parent / "frontend"\napp.frontend("/", directory=ui)\n',
        "backend/tests/test_app.py": "",
        "backend/scripts/prestart.sh": "alembic upgrade head",
        "compose.yml": "services:\n  db:\n    image: postgres:18\n  backend:\n    build: {context: ., dockerfile: backend/Dockerfile}\n    depends_on: [db]\n    healthcheck: {test: [CMD, curl, localhost]}\n",
        "compose.override.yml": (
            "services:\n  mailpit: {image: axllent/mailpit}\n  playwright:\n"
            "    build: {dockerfile: frontend/Dockerfile.playwright}\n    depends_on: [backend, mailpit]\n"
            "    environment: [PLAYWRIGHT_BASE_URL=http://backend:8000]\n"
        ),
    }


def test_backend_builds_vite_assets_and_runs_migrations_before_pytest(tmp_path: Path):
    jobs = _ci(_write(tmp_path, _fullstack_files()))["jobs"]
    steps = jobs["test-backend"]["steps"]
    names = [s["name"] for s in steps]
    build = names.index("Build frontend for backend")
    migrate = names.index("Initialize backend database")
    test = names.index("Run tests (python)")
    assert names.index("Set up Bun") < names.index("Install frontend dependencies") < build < migrate < test
    assert steps[build]["working-directory"] == "frontend"
    assert steps[migrate]["env"]["DATABASE_URL"] == steps[test]["env"]["DATABASE_URL"]
    assert "@localhost:5432/" in steps[test]["env"]["DATABASE_URL"]
    e2e = jobs["test-e2e"]["steps"]
    compose = [s for s in e2e if s.get("run", "").startswith("docker compose")]
    assert all(s["working-directory"] == "." for s in compose)
    assert "build backend playwright" in compose[0]["run"]
    assert "scripts/prestart.sh" in compose[1]["run"]
    assert "--wait " in compose[2]["run"]
    assert compose[3]["run"].endswith("run --rm playwright bun run test")
    assert compose[4]["if"] == "always()"
    assert not any("playwright install" in s.get("run", "") for s in e2e)


def test_unrelated_vite_output_and_incomplete_compose_keep_plain_jobs(tmp_path: Path):
    files = _fullstack_files()
    files["frontend/vite.config.ts"] = 'export default { build: { outDir: "dist" } }'
    files["compose.override.yml"] = "services: {playwright: {image: other}}"
    doc = _ci(_write(tmp_path, files))
    assert not any("frontend" in cmd or "prestart.sh" in cmd for cmd in _runs(doc, "test-backend"))
    assert any("playwright install" in cmd for cmd in _runs(doc, "test-e2e"))


def test_regenerate_fullstack_keeps_custom_steps_and_retires_browser_install(tmp_path: Path):
    files = _fullstack_files()
    override = files.pop("compose.override.yml")
    root = _write(tmp_path, files)
    runner = CliRunner()
    args = ["generate", "--path", str(root), "--yes", "--no-k8s"]
    assert runner.invoke(app, args).exit_code == 0
    path = root / ".github/workflows/ci.yml"
    old = path.read_text()
    assert "Install Playwright browsers" in old
    path.write_text(
        old.replace(
            "      - name: Install Playwright browsers",
            "      - name: Custom check\n        run: echo ready\n      - name: Install Playwright browsers",
        )
    )
    (root / "compose.override.yml").write_text(override)
    assert runner.invoke(app, args).exit_code == 0
    updated = path.read_text()
    assert "Custom check" in updated
    assert "Install Playwright browsers" not in updated
    assert updated.count("run --rm playwright bun run test") == 1
    assert runner.invoke(app, args).exit_code == 0
    assert path.read_text() == updated


def test_browser_setup_uses_host_on_non_linux_runner(tmp_path: Path):
    files = _fullstack_files()
    files[".heurix.toml"] = '[ci.runners]\ntest-e2e = "macos-latest"\n'
    steps = _ci(_write(tmp_path, files))["jobs"]["test-e2e"]["steps"]
    assert any("playwright install" in step.get("run", "") for step in steps)
    assert all("docker compose" not in step.get("run", "") for step in steps)
