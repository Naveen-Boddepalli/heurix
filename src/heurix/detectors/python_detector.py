"""
Python Language and Ecosystem Detector.
"""

from __future__ import annotations

import configparser
import posixpath
import re
import sys
from collections.abc import Sequence
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from heurix.core.context import LanguageContext, MonorepoPackage, ProjectContext, ServiceRequirement
from heurix.core.indexer import RepoIndexer
from heurix.core.monorepo import NON_PACKAGE_DIRS, discover_monorepo_topology
from heurix.core.versions import satisfies_range
from heurix.detectors.base import BaseDetector

PYTHON_MOCK_SERVICES = {"fakeredis", "mockredispy", "testing.postgresql", "pgmock", "mongomock"}

_MOCK_DEP_PATTERN = re.compile(
    r"(?:testing[._-]postgresql|fakeredis|mockredispy|pgmock|mongomock)(?:\[[^\]]*\])?",
    re.IGNORECASE,
)
_CLASSIFIER_PYTHON_RE = re.compile(r"Programming Language :: Python :: (3\.\d+)")
_TOX_PY_FACTOR_RE = re.compile(r"^(?:py)?(3)\.?(\d+)$", re.IGNORECASE)


# ubuntu-latest is Ubuntu 26.04, and actions/python-versions has nothing older than 3.10 for it.
_OLDEST_PYTHON = (3, 10)
_RUNNER_POLICY_RE = re.compile(r"^\s*(?:runner|os|runs[_-]on)\s*=|^\s*\[ci\.runners\]", re.MULTILINE)


def _python_usable(version: str, floor: tuple[int, int] | None, requires: object) -> bool:
    """Whether CI can install `version` (at least `floor`) and `requires-python` allows it."""
    major, minor = (int(part) for part in version.split(".")[:2])
    if floor and (major, minor) < floor:
        return False
    return not requires or satisfies_range(version, str(requires)) is not False


def _extract_pg_credentials(context: ProjectContext, indexer: RepoIndexer | None = None) -> tuple[str, str, str]:
    """Extract postgres user, password, db from context.env_vars, .env templates, or parsed DATABASE_URL."""
    user = context.env_vars.get("POSTGRES_USER")
    password = context.env_vars.get("POSTGRES_PASSWORD")
    db = context.env_vars.get("POSTGRES_DB")

    db_url = context.env_vars.get("DATABASE_URL")
    if indexer:
        for ef in [".env.example", ".env.template", ".env.sample", ".env.dist", ".env.local.example"]:
            if indexer.has_file(ef):
                content = indexer.read_text(ef) or ""
                for line in content.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if k == "DATABASE_URL" and not db_url:
                            db_url = v
                        elif k == "POSTGRES_USER" and not user:
                            user = v
                        elif k == "POSTGRES_PASSWORD" and not password:
                            password = v
                        elif k == "POSTGRES_DB" and not db:
                            db = v

    if db_url:
        m = re.match(
            r"^(?:postgres(?:ql)?|pg)://(?:([^:]+)(?::([^@]+))?@)?([^:/]+)(?::(\d+))?/(.+)$",
            db_url.strip(),
        )
        if m:
            if not user and m.group(1):
                user = m.group(1)
            if not password and m.group(2):
                password = m.group(2)
            if not db and m.group(5):
                db = m.group(5).split("?")[0]

    return user or "test_user", password or "test_password", db or "test_db"


_ROOT_INDICATORS = (
    "pyproject.toml",
    "requirements.txt",
    "Pipfile",
    "setup.py",
    "setup.cfg",
    ".python-version",
    "uv.lock",
    "poetry.lock",
)
_ROOT_PACKAGE_MANIFESTS = (
    "pyproject.toml",
    "requirements.txt",
    "Pipfile",
    "setup.py",
    "setup.cfg",
    "uv.lock",
    "poetry.lock",
)


def _join(base_dir: str, fname: str) -> str:
    return fname if base_dir == "." else f"{base_dir}/{fname}"


def _strip_python_mock_deps(deps_lower: str) -> tuple[str, list[str]]:
    """Strip mock service package references (including extras) from dependency text."""
    found_mocks = sorted({m.split("[")[0] for m in _MOCK_DEP_PATTERN.findall(deps_lower)})
    cleaned = _MOCK_DEP_PATTERN.sub("", deps_lower)
    return cleaned, found_mocks


def _extract_classifier_versions(data: dict[str, Any]) -> list[str]:
    """
    Extract discrete Python 3.x minor versions from pyproject.toml Trove classifiers
    across `[project].classifiers` and `[tool.poetry].classifiers`, sorted numerically.
    """
    if not isinstance(data, dict):
        return []

    raw_classifiers: list[Any] = []
    project = data.get("project")
    if isinstance(project, dict) and isinstance(project.get("classifiers"), list):
        raw_classifiers.extend(project["classifiers"])

    tool = data.get("tool")
    if isinstance(tool, dict):
        poetry = tool.get("poetry")
        if isinstance(poetry, dict) and isinstance(poetry.get("classifiers"), list):
            raw_classifiers.extend(poetry["classifiers"])

    versions: dict[tuple[int, int], str] = {}
    for entry in raw_classifiers:
        if not isinstance(entry, str):
            continue
        match = _CLASSIFIER_PYTHON_RE.fullmatch(entry.strip())
        if match:
            ver = match.group(1)
            major_s, minor_s = ver.split(".", 1)
            versions[(int(major_s), int(minor_s))] = ver

    return [versions[k] for k in sorted(versions)]


def _split_tox_envlist_tokens(raw_envlist: str) -> list[str]:
    """Split tox envlist on commas, newlines, and whitespace outside {...} braces."""
    tokens: list[str] = []
    buf: list[str] = []
    depth = 0
    for line in raw_envlist.splitlines():
        cleaned_line = re.sub(r"(?:^|\s)#.*$", "", line)
        for ch in cleaned_line:
            if ch == "{":
                depth += 1
                buf.append(ch)
            elif ch == "}":
                depth = max(0, depth - 1)
                buf.append(ch)
            elif depth == 0 and (ch == "," or ch.isspace()):
                tok = "".join(buf).strip()
                if tok:
                    tokens.append(tok)
                buf = []
            else:
                buf.append(ch)
        if depth == 0:
            tok = "".join(buf).strip()
            if tok:
                tokens.append(tok)
            buf = []
    tail = "".join(buf).strip()
    if tail:
        tokens.append(tail)
    return tokens


def _expand_tox_braces(token: str, max_results: int = 128) -> list[str]:
    """Expand brace factor expressions like `py{310,311,312}-django{42,50}` safely."""
    results = [token]
    while True:
        next_results: list[str] = []
        expanded_any = False
        for item in results:
            match = re.search(r"\{([^{}]+)\}", item)
            if not match:
                next_results.append(item)
                continue
            expanded_any = True
            prefix = item[: match.start()]
            suffix = item[match.end() :]
            for alt in match.group(1).split(","):
                next_results.append(f"{prefix}{alt.strip()}{suffix}")
                if len(next_results) >= max_results:
                    break
            if len(next_results) >= max_results:
                break
        results = next_results
        if not expanded_any or len(results) >= max_results:
            break
    return results


def _extract_tox_versions(content: str) -> list[str]:
    """
    Parse tox.ini `[tox]` `envlist` / `env_list` using ConfigParser(interpolation=None),
    expanding brace factor expressions and extracting sorted Python 3.x versions.
    """
    if not content or not content.strip():
        return []

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(content)
    except Exception:
        return []

    if not parser.has_section("tox"):
        return []

    raw_envlist = parser.get("tox", "envlist", fallback=None) or parser.get("tox", "env_list", fallback=None)
    if not raw_envlist:
        return []

    versions: dict[tuple[int, int], str] = {}
    for token in _split_tox_envlist_tokens(raw_envlist):
        for expanded in _expand_tox_braces(token):
            for factor in re.split(r"[-_]", expanded):
                match = _TOX_PY_FACTOR_RE.fullmatch(factor.strip())
                if match:
                    major, minor = int(match.group(1)), int(match.group(2))
                    versions[(major, minor)] = f"{major}.{minor}"

    return [versions[k] for k in sorted(versions)]


# Dependency groups and extras installed for CI on top of the defaults: the ones that usually
# hold the test runner and linters. Installing every group pulls in docs toolchains and, in
# repositories that keep one group per Django or Python version, groups that can't coexist.
_CI_GROUP_NAMES = ("dev", "test", "tests", "testing", "lint", "linting")
# Extra requirement files with test and lint tools, installed after requirements.txt.
_DEV_REQUIREMENTS_FILES = (
    "requirements-dev.txt",
    "requirements_dev.txt",
    "dev-requirements.txt",
    "requirements-test.txt",
    "requirements_test.txt",
    "test-requirements.txt",
    "requirements/dev.txt",
    "requirements/development.txt",
    "requirements/test.txt",
    "requirements/tests.txt",
    "requirements/testing.txt",
)
# The runner has no pipenv, and `pipenv install` leaves out [dev-packages], where the test runner
# and linters usually are. `--deploy` fails the job when Pipfile.lock is out of date.
_PIPENV_INSTALL_LOCKED = "pip install pipenv && pipenv install --deploy --dev"
_PIPENV_INSTALL = "pip install pipenv && pipenv install --dev"
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[([^\]]*)\])?")
_REQ_INCLUDE_RE = re.compile(r"^(?:-r|--requirement)(?:\s*=\s*|\s*)(\S+)$")
_EGG_RE = re.compile(r"#egg=([A-Za-z0-9._-]+)")
# pytest collects these by default; unittest and Django's runner collect `test*.py`.
_PYTEST_FILE_RE = re.compile(r"^(?:test_.*|.*_test)\.py$")
_UNITTEST_FILE_RE = re.compile(r"^test.*\.py$")
# What unittest can collect from a file: TestCase subclasses (often of a project's own base class),
# `load_tests`, or tests imported from another module. A standalone `test.py` script has none.
_UNITTEST_CONTENT_RE = re.compile(
    r"^[ \t]*(?:(?:import|from)\b.*(?:\bunittest\b|\bimport[ \t]*\*)|class[ \t]+\w+[ \t]*\(\s*[^)\s])|\bload_tests\b",
    re.MULTILINE,
)
_PYTEST_COLLECTION_RE = re.compile(r"python_files|--doctest-modules|--doctest-glob")


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_requirement(spec: str) -> tuple[str, list[str]] | None:
    """(normalized name, extras) of a PEP 508 requirement, or None for paths and URLs."""
    spec = spec.strip()
    if spec.startswith((".", "/")) or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", spec):
        egg = _EGG_RE.search(spec)
        return (_normalize_name(egg.group(1)), []) if egg else None
    match = _REQ_NAME_RE.match(spec)
    if not match:
        return None
    extras = [e.strip() for e in (match.group(2) or "").split(",") if e.strip()]
    return _normalize_name(match.group(1)), extras


def _parse_requirements_file(content: str) -> tuple[list[str], list[str]]:
    """Requirement specs and `-r` includes of a requirements file. Constraints (`-c`) install nothing."""
    specs: list[str] = []
    includes: list[str] = []
    for raw in content.replace("\\\n", " ").splitlines():
        line = re.sub(r"(?:^|\s)#.*$", "", raw).strip()
        if not line:
            continue
        include = _REQ_INCLUDE_RE.match(line)
        if include:
            includes.append(include.group(1))
        elif not line.startswith("-"):
            specs.append(line)
    return specs, includes


def _requirements_closure(indexer: RepoIndexer, paths: Sequence[str]) -> list[str]:
    """The requirement files pip reads for `paths`, following `-r` includes relative to each file."""
    seen: list[str] = []

    def visit(path: str) -> None:
        if path in seen or not indexer.has_file(path):
            return
        seen.append(path)
        _, includes = _parse_requirements_file(indexer.read_text(path) or "")
        for inc in includes:
            if "://" not in inc:
                visit(posixpath.normpath(posixpath.join(posixpath.dirname(path), inc)))

    for path in paths:
        visit(path)
    return seen


def _ci_extra(extras: dict[str, Any]) -> str | None:
    """The extra that brings test tools, or None: `scrapy[bpython]` would only add an unrelated package."""
    for name in _CI_GROUP_NAMES:
        if name in extras:
            return name
    for name, specs in extras.items():
        if _has_pytest(_installed_names(_string_list(specs), "", {})):
            return name
    return "all" if "all" in extras else None


def _setup_cfg_package(content: str) -> tuple[str, list[str], dict[str, Any]] | None:
    """(name, dependencies, extras) of a package that setuptools reads from setup.cfg, or None."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment, method-assign]
    try:
        parser.read_string(content)
    except configparser.Error:
        return None
    name = parser.get("metadata", "name", fallback="").strip()
    if not name:
        return None

    def specs(value: str) -> list[str]:
        lines = [line.strip() for line in value.splitlines()]
        return [line for line in lines if line and not line.startswith(("#", "file:"))]

    extras = dict(parser.items("options.extras_require")) if parser.has_section("options.extras_require") else {}
    return (
        _normalize_name(name),
        specs(parser.get("options", "install_requires", fallback="")),
        {extra: specs(value) for extra, value in extras.items()},
    )


def _test_requirements(indexer: RepoIndexer, base_dir: str) -> tuple[str, set[str]] | None:
    """The requirements file that brings in pytest, test files before dev files, and the names it installs."""
    for candidate in sorted(_DEV_REQUIREMENTS_FILES, key=lambda name: "test" not in name):
        names: set[str] = set()
        for path in _requirements_closure(indexer, [_join(base_dir, candidate)]):
            specs, _ = _parse_requirements_file(indexer.read_text(path) or "")
            names |= _installed_names(specs, "", {})
        if _has_pytest(names):
            return candidate, names
    return None


def _group_specs(groups: dict[str, Any], name: str, seen: set[str] | None = None) -> list[str]:
    """Requirement specs of a PEP 735 dependency group, following `include-group`."""
    seen = set() if seen is None else seen
    if name in seen:
        return []
    seen.add(name)
    specs: list[str] = []
    entries = groups.get(name)
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, str):
            specs.append(entry)
        elif isinstance(entry, dict) and isinstance(entry.get("include-group"), str):
            specs.extend(_group_specs(groups, entry["include-group"], seen))
    return specs


def _installed_names(specs: Sequence[str], project_name: str, extras: dict[str, Any]) -> set[str]:
    """Distribution names the specs install, expanding a project's references to its own extras."""
    names: set[str] = set()
    pending = list(specs)
    seen_extras: set[str] = set()
    while pending:
        parsed = _parse_requirement(pending.pop())
        if parsed is None:
            continue
        name, wanted = parsed
        if project_name and name == project_name:
            for extra in wanted:
                deps = extras.get(extra)
                if extra not in seen_extras and isinstance(deps, list):
                    seen_extras.add(extra)
                    pending.extend(d for d in deps if isinstance(d, str))
            continue
        names.add(name)
    return names


def _string_list(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _has_pytest(names: set[str]) -> bool:
    return any(n == "pytest" or n.startswith("pytest-") for n in names)


def _pytest_group(groups: dict[str, Any], skip: set[str]) -> str | None:
    """The first dependency group that installs pytest, for test dependencies kept outside the usual names."""
    for name in groups:
        if name not in skip and _has_pytest(_installed_names(_group_specs(groups, name), "", {})):
            return name
    return None


def _uv_sync(
    frozen: bool,
    tool_uv: dict[str, Any],
    project_name: str,
    project_deps: list[str],
    opt_deps: dict[str, Any],
    dep_groups: dict[str, Any],
) -> tuple[str, set[str]]:
    """
    `uv sync` with the default groups plus the test and lint groups, and the names it installs.

    uv installs the `dev` group (or `[tool.uv] default-groups`) by default. Groups or extras named
    in `[tool.uv] conflicts` can't be installed together, so they are left out.
    """
    conflict_groups: set[str] = set()
    conflict_extras: set[str] = set()
    raw_conflicts = tool_uv.get("conflicts")
    for conflict_set in raw_conflicts if isinstance(raw_conflicts, list) else []:
        for item in conflict_set if isinstance(conflict_set, list) else []:
            if isinstance(item, dict):
                if isinstance(item.get("group"), str):
                    conflict_groups.add(item["group"])
                if isinstance(item.get("extra"), str):
                    conflict_extras.add(item["extra"])

    groups = dict(dep_groups)
    legacy_dev = _string_list(tool_uv.get("dev-dependencies"))
    if legacy_dev:
        current = groups.get("dev")
        groups["dev"] = [*(current if isinstance(current, list) else []), *legacy_dev]

    flags: list[str] = []
    default_groups = tool_uv.get("default-groups", ["dev"])
    if default_groups == "all":
        installed_groups = list(groups)
    else:
        defaults = _string_list(default_groups)
        installed_groups = [g for g in defaults if g in groups]
        for group in _CI_GROUP_NAMES:
            if group in groups and group not in defaults and group not in conflict_groups:
                flags.append(f"--group {group}")
                installed_groups.append(group)

    installed_extras = list(opt_deps)
    if opt_deps:
        if conflict_extras & set(opt_deps):
            installed_extras = [e for e in opt_deps if e not in conflict_extras]
            flags = [f"--extra {e}" for e in installed_extras] + flags
        else:
            flags.insert(0, "--all-extras")

    specs = list(project_deps)
    specs += [d for extra in installed_extras for d in _string_list(opt_deps.get(extra))]
    specs += [s for group in installed_groups for s in _group_specs(groups, group)]
    names = _installed_names(specs, project_name, opt_deps)
    if not _has_pytest(names):
        test_group = _pytest_group(groups, set(installed_groups) | conflict_groups)
        if test_group:
            flags.append(f"--group {test_group}")
            names |= _installed_names(_group_specs(groups, test_group), project_name, opt_deps)
    cmd = " ".join(["uv sync", *(["--frozen"] if frozen else []), *flags])
    return cmd, names


def _poetry_names(
    tool_sec: dict[str, Any], project_name: str, project_deps: list[str], opt_deps: dict[str, Any]
) -> set[str]:
    """Names `poetry install` installs: main dependencies and every group not marked optional."""
    names = _installed_names(project_deps, project_name, opt_deps)
    raw_poetry = tool_sec.get("poetry")
    poetry: dict[str, Any] = raw_poetry if isinstance(raw_poetry, dict) else {}
    tables: list[Any] = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
    raw_groups = poetry.get("group")
    for group in raw_groups.values() if isinstance(raw_groups, dict) else []:
        if isinstance(group, dict) and not group.get("optional"):
            tables.append(group.get("dependencies"))
    for table in tables:
        if isinstance(table, dict):
            names |= {_normalize_name(k) for k in table if k.lower() != "python"}
    return names


def _pipfile_names(content: str) -> set[str]:
    try:
        data = tomllib.loads(content) if content else {}
    except ValueError:
        return set()
    names: set[str] = set()
    for section in ("packages", "dev-packages"):
        table = data.get(section)
        if isinstance(table, dict):
            names |= {_normalize_name(k) for k in table}
    return names


def _python_test_files(indexer: RepoIndexer, base_dir: str, other_packages: Sequence[str]) -> list[str]:
    """Python test files (`test*.py`, `*_test.py`) in `base_dir`, leaving out other packages' directories."""
    prefix = "" if base_dir == "." else f"{base_dir}/"
    skip = [d for d in other_packages if d != base_dir and (not prefix or d.startswith(prefix))]
    found: list[str] = []
    for path in indexer.files:
        if not path.endswith(".py") or not path.startswith(prefix):
            continue
        if any(path.startswith(f"{d}/") for d in skip):
            continue
        parts = path[len(prefix) :].split("/")
        if any(part.startswith(".") for part in parts[:-1]):
            continue
        if _PYTEST_FILE_RE.match(parts[-1]) or _UNITTEST_FILE_RE.match(parts[-1]):
            found.append(path)
    return found


def _unittest_discoverable(indexer: RepoIndexer, base_dir: str, path: str) -> bool:
    """
    unittest discovery only descends into packages (every directory below `base_dir` needs
    `__init__.py`), and a run that collects no tests fails since Python 3.12.
    """
    prefix = "" if base_dir == "." else f"{base_dir}/"
    dirs = path[len(prefix) :].split("/")[:-1]
    if not all(indexer.has_file(f"{prefix}{'/'.join(dirs[: i + 1])}/__init__.py") for i in range(len(dirs))):
        return False
    text = indexer.read_text(path)
    return text is None or bool(_UNITTEST_CONTENT_RE.search(text))


def _has_root_python(indexer: RepoIndexer, py_sub_dirs: Sequence[str]) -> bool:
    """
    A root Python job needs a manifest, or test files to run. Scripts alone (build helpers, seed
    data, doc tools) have nothing to install or test.
    """
    if any(indexer.has_file(f) for f in _ROOT_PACKAGE_MANIFESTS):
        return True
    return any(
        _PYTEST_FILE_RE.match(posixpath.basename(f)) or _unittest_discoverable(indexer, ".", f)
        for f in _python_test_files(indexer, ".", py_sub_dirs)
    )


def _is_virtual_uv_workspace(indexer: RepoIndexer, py_sub_dirs: Sequence[str]) -> bool:
    """
    A root pyproject.toml that declares `[tool.uv.workspace]` but no `[project]`, with no
    test files of its own: like a virtual Cargo manifest, it only ties the members to
    one uv.lock, so a job there would install the dev tools and test nothing.
    """
    try:
        data = tomllib.loads(indexer.read_text("pyproject.toml") or "")
    except (tomllib.TOMLDecodeError, ValueError):
        return False
    tool = data.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    if not isinstance(uv, dict) or not isinstance(uv.get("workspace"), dict) or "project" in data:
        return False
    return not _python_test_files(indexer, ".", py_sub_dirs)


def _has_root_scripts(indexer: RepoIndexer, py_sub_dirs: Sequence[str]) -> bool:
    for py_file in indexer.find_files("*.py"):
        if any(py_file == d or py_file.startswith(f"{d}/") for d in py_sub_dirs):
            continue
        top = py_file.split("/", 1)[0].lower() if "/" in py_file else ""
        if top and top in NON_PACKAGE_DIRS:
            continue
        return True
    return False


class PythonDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "Python"

    def detect(self, indexer: RepoIndexer) -> bool:
        if any(indexer.has_file(f) for f in _ROOT_INDICATORS):
            return True
        if discover_monorepo_topology(indexer).packages_by_lang.get("python"):
            return True
        return bool(indexer.find_files("*.py"))

    def _detect_root_lockfile(self, indexer: RepoIndexer) -> tuple[str, str, str] | None:
        if indexer.has_file("uv.lock"):
            return ("uv", "uv sync --frozen", "uv.lock")
        if indexer.has_file("poetry.lock"):
            return ("poetry", "poetry install --no-interaction", "poetry.lock")
        if indexer.has_file("Pipfile.lock"):
            return ("pipenv", _PIPENV_INSTALL_LOCKED, "Pipfile.lock")
        if indexer.has_file("Pipfile"):
            return ("pipenv", _PIPENV_INSTALL, "Pipfile")
        return None

    def _analyze_python_dir(
        self,
        indexer: RepoIndexer,
        context: ProjectContext,
        base_dir: str,
        add_language_ctx: bool = True,
        *,
        add_monorepo_pkg: bool | None = None,
        is_workspace_root: bool | None = None,
        root_version: tuple[str, str] | None = None,
        root_lockfile: tuple[str, str, str] | None = None,
        other_packages: Sequence[str] = (),
    ) -> LanguageContext:
        pkg_path = None if base_dir == "." else base_dir
        pyproject_path = _join(base_dir, "pyproject.toml")
        pyproject_content = (indexer.read_text(pyproject_path) or "") if indexer.has_file(pyproject_path) else ""
        pyproject_data: dict[str, Any] = {}
        if pyproject_content:
            try:
                parsed = tomllib.loads(pyproject_content)
                if isinstance(parsed, dict):
                    pyproject_data = parsed
            except Exception as e:
                pyproject_data = {}
                context.add_warning(
                    f"Could not parse {pyproject_path} ({e}); its Python version, "
                    "dependencies and tool settings were ignored, so generated CI may be incomplete."
                )

        # 1. Determine Runtime Version
        runtime_version = "3.12"
        version_source = "default"
        version_range: str | None = None

        py_ver_path = _join(base_dir, ".python-version")
        tool_ver_path = _join(base_dir, ".tool-versions")
        if indexer.has_file(py_ver_path):
            raw = indexer.read_text(py_ver_path) or ""
            match = re.search(r"(\d+\.\d+)", raw.strip())
            if match:
                runtime_version = match.group(1)
                version_source = ".python-version"
        elif indexer.has_file(tool_ver_path):
            raw = indexer.read_text(tool_ver_path) or ""
            match = re.search(r"python\s+(\d+\.\d+)", raw)
            if match:
                runtime_version = match.group(1)
                version_source = ".tool-versions"
        elif runtime_txt_match := re.search(
            r"python-(\d+\.\d+)", indexer.read_text(_join(base_dir, "runtime.txt")) or ""
        ):
            runtime_version = runtime_txt_match.group(1)
            version_source = "runtime.txt"
        req_python = None
        if pyproject_data:
            req_python = (
                pyproject_data.get("project", {}).get("requires-python")
                if isinstance(pyproject_data.get("project"), dict)
                else None
            ) or (
                pyproject_data.get("tool", {}).get("poetry", {}).get("dependencies", {}).get("python")
                if isinstance(pyproject_data.get("tool"), dict)
                and isinstance(pyproject_data.get("tool", {}).get("poetry"), dict)
                and isinstance(pyproject_data.get("tool", {}).get("poetry", {}).get("dependencies"), dict)
                else None
            )
            if req_python and version_source == "default":
                match = re.search(r"(\d+\.\d+)", str(req_python))
                if match:
                    runtime_version = match.group(1)
                    version_source = "pyproject.toml"
                    version_range = str(req_python)

        if version_source == "default" and base_dir != "." and root_version and root_version[1] != "default":
            runtime_version, version_source = root_version

        # Extract discrete matrix_versions unconditionally even when .python-version/.tool-versions exists
        classifier_versions = _extract_classifier_versions(pyproject_data) if pyproject_data else []
        tox_path = _join(base_dir, "tox.ini")
        tox_versions = _extract_tox_versions(indexer.read_text(tox_path) or "") if indexer.has_file(tox_path) else []

        # setup-python can't install these on the default runner; uv downloads its own Python.
        uses_uv = (
            indexer.has_file(_join(base_dir, "uv.lock"))
            or (root_lockfile is not None and root_lockfile[0] == "uv")
            or "[tool.uv" in pyproject_content
        )
        floor = None if uses_uv or _RUNNER_POLICY_RE.search(indexer.read_text(".heurix.toml") or "") else _OLDEST_PYTHON
        from_classifiers = len(classifier_versions) >= 2
        declared = classifier_versions if from_classifiers else tox_versions
        declared_source = "pyproject.toml" if from_classifiers else "tox.ini"
        usable = [v for v in declared if _python_usable(v, floor, req_python)] if len(declared) >= 2 else declared
        if usable != declared:
            dropped = ", ".join(v for v in declared if v not in usable)
            context.add_explain(
                f"Leaving out Python {dropped} from {_join(base_dir, declared_source)}: the runner can't install it or "
                "requires-python excludes it. List versions under [matrix] in .heurix.toml to choose them yourself"
            )
            if len(usable) == 1 and version_source == "default":
                runtime_version, version_source = usable[0], declared_source
        if version_range and not _python_usable(runtime_version, floor, None):
            # `requires-python = ">=3.6"`: the oldest version the runner has, if the range allows it.
            oldest = f"{_OLDEST_PYTHON[0]}.{_OLDEST_PYTHON[1]}"
            if satisfies_range(oldest, version_range):
                runtime_version = oldest

        matrix_versions: list[str] = []
        if len(usable) >= 2:
            matrix_versions = usable
            if version_source == "default":
                runtime_version = matrix_versions[-1]
                version_source = declared_source

        scope_label = f" in {base_dir}" if base_dir != "." else ""
        context.add_explain(f"Detected Python {runtime_version}{scope_label} (via {version_source})")
        if matrix_versions:
            context.add_explain(f"Detected Python matrix versions{scope_label}: {matrix_versions}")

        # 2. Package Manager, install command, and the packages that install puts in the environment
        raw_tool = pyproject_data.get("tool")
        tool_sec: dict[str, Any] = raw_tool if isinstance(raw_tool, dict) else {}
        raw_uv = tool_sec.get("uv")
        tool_uv: dict[str, Any] | None = raw_uv if isinstance(raw_uv, dict) else None
        raw_project = pyproject_data.get("project")
        project_sec: dict[str, Any] = raw_project if isinstance(raw_project, dict) else {}
        project_name = _normalize_name(str(project_sec["name"])) if isinstance(project_sec.get("name"), str) else ""
        project_deps = _string_list(project_sec.get("dependencies"))
        raw_opt = project_sec.get("optional-dependencies")
        opt_deps: dict[str, Any] = raw_opt if isinstance(raw_opt, dict) else {}
        raw_groups = pyproject_data.get("dependency-groups")
        dep_groups: dict[str, Any] = raw_groups if isinstance(raw_groups, dict) else {}

        package_manager = "pip"
        install_cmd = ""
        cache_dependency_path: str | None = None
        installed: set[str] = set()
        # pip-based installs can take `pytest` as an extra package when the tests need it.
        pip_install = False
        requirement_files: list[str] = []

        uv_lock = _join(base_dir, "uv.lock")
        poetry_lock = _join(base_dir, "poetry.lock")
        pipfile_lock = _join(base_dir, "Pipfile.lock")
        pipfile = _join(base_dir, "Pipfile")
        req_txt = _join(base_dir, "requirements.txt")
        setup_py = _join(base_dir, "setup.py")

        if indexer.has_file(uv_lock) or tool_uv is not None:
            package_manager = "uv"
            install_cmd, installed = _uv_sync(
                indexer.has_file(uv_lock), tool_uv or {}, project_name, project_deps, opt_deps, dep_groups
            )
            cache_dependency_path = uv_lock if indexer.has_file(uv_lock) else pyproject_path
            via = uv_lock if indexer.has_file(uv_lock) else f"{pyproject_path} [tool.uv]"
            context.add_explain(f"Detected Package Manager: uv (via {via})")
        elif indexer.has_file(poetry_lock):
            package_manager = "poetry"
            install_cmd = "poetry install --no-interaction"
            cache_dependency_path = poetry_lock
            installed = _poetry_names(tool_sec, project_name, project_deps, opt_deps)
            context.add_explain(f"Detected Package Manager: poetry (via {poetry_lock})")
        elif indexer.has_file(pipfile_lock) or indexer.has_file(pipfile):
            package_manager = "pipenv"
            install_cmd = _PIPENV_INSTALL_LOCKED if indexer.has_file(pipfile_lock) else _PIPENV_INSTALL
            cache_dependency_path = pipfile_lock if indexer.has_file(pipfile_lock) else pipfile
            installed = _pipfile_names(indexer.read_text(pipfile) or "")
            context.add_explain(f"Detected Package Manager: pipenv (via {pipfile})")
        elif indexer.has_file(req_txt):
            pip_install = True
            rel_files = ["requirements.txt"]
            requirement_files = _requirements_closure(indexer, [req_txt])
            for candidate in _DEV_REQUIREMENTS_FILES:
                path = _join(base_dir, candidate)
                if indexer.has_file(path) and path not in requirement_files:
                    rel_files.append(candidate)
                    requirement_files = _requirements_closure(indexer, [_join(base_dir, f) for f in rel_files])
            install_cmd = "pip install " + " ".join(f"-r {f}" for f in rel_files)
            cache_dependency_path = req_txt
            for path in requirement_files:
                specs, _ = _parse_requirements_file(indexer.read_text(path) or "")
                installed |= _installed_names(specs, "", {})
            context.add_explain(f"Detected Package Manager: pip (via {', '.join(requirement_files)})")
        elif base_dir != "." and root_lockfile is not None:
            package_manager, install_cmd, cache_dependency_path = root_lockfile
            if package_manager == "uv":
                install_cmd, installed = _uv_sync(True, {}, project_name, project_deps, opt_deps, dep_groups)
            elif package_manager == "poetry":
                installed = _poetry_names(tool_sec, project_name, project_deps, opt_deps)
            else:
                installed = _pipfile_names(indexer.read_text("Pipfile") or "")
            context.add_explain(
                f"Inherited workspace Package Manager{scope_label}: {package_manager} (via {cache_dependency_path})"
            )
        elif indexer.has_file(pyproject_path):
            pip_install = True
            # Before `[project]`, setuptools packages kept their metadata in setup.cfg (django/channels).
            cfg_package = None
            if not project_sec and not isinstance(tool_sec.get("poetry"), dict):
                cfg_package = _setup_cfg_package(indexer.read_text(_join(base_dir, "setup.cfg")) or "")
            installable = bool(project_sec) or indexer.has_file(setup_py) or cfg_package is not None
            extra = None
            if cfg_package is not None:
                project_name, project_deps, opt_deps = cfg_package
                extra = _ci_extra(opt_deps)
            elif installable and opt_deps:
                extra = _ci_extra(opt_deps)
            groups = [g for g in _CI_GROUP_NAMES if g in dep_groups]
            if not _has_pytest(_installed_names([s for g in groups for s in _group_specs(dep_groups, g)], "", {})):
                test_group = _pytest_group(dep_groups, set(groups))
                if test_group:
                    groups.append(test_group)
            parts = ["pip install"]
            if installable:
                parts.append(f"-e '.[{extra}]'" if extra else "-e .")
            parts.extend(f"--group {g}" for g in groups)
            if len(parts) > 1:
                install_cmd = " ".join(parts)
                if groups:
                    # `pip install --group` (PEP 735) needs pip 25.1 or newer.
                    install_cmd = f"python -m pip install --upgrade pip && {install_cmd}"
                cache_dependency_path = pyproject_path
            specs = project_deps if installable else []
            specs = specs + (_string_list(opt_deps.get(extra)) if extra else [])
            specs = specs + [s for g in groups for s in _group_specs(dep_groups, g)]
            installed = _installed_names(specs, project_name, opt_deps)
            context.add_explain(f"Detected Package Manager: pip (via {pyproject_path}, cmd: {install_cmd or 'none'})")
        elif indexer.has_file(setup_py):
            pip_install = True
            # A setup.py often only calls setup(), with the metadata and extras in setup.cfg (HTTPie).
            cfg_package = _setup_cfg_package(indexer.read_text(_join(base_dir, "setup.cfg")) or "")
            extra = None
            if cfg_package is not None:
                project_name, project_deps, opt_deps = cfg_package
                extra = _ci_extra(opt_deps)
                specs = project_deps + (_string_list(opt_deps.get(extra)) if extra else [])
                installed = _installed_names(specs, project_name, opt_deps)
            install_cmd = f"pip install -e '.[{extra}]'" if extra else "pip install -e ."
            cache_dependency_path = setup_py
            context.add_explain(f"Detected Package Manager: pip (via {setup_py}, cmd: {install_cmd})")

        # A package's own metadata often leaves out its test tools: Celery keeps them in requirements/test.txt.
        if pip_install and install_cmd and not requirement_files and not _has_pytest(installed):
            has_tests = bool(_python_test_files(indexer, base_dir, other_packages))
            found = _test_requirements(indexer, base_dir) if has_tests else None
            if found:
                test_file, names = found
                install_cmd += f" -r {test_file}"
                installed |= names
                context.add_explain(f"Installing the test requirements{scope_label} from {test_file}")

        # 3. Framework & Dependency Scanning
        framework: str | None = None
        deps_text = ""
        dep_files = [_join(base_dir, fn) for fn in ["pyproject.toml", "requirements.txt", "Pipfile", "setup.py"]]
        dep_files += [f for f in requirement_files if f not in dep_files]
        for path in dep_files:
            c = indexer.read_text(path)
            if c:
                deps_text += "\n" + c

        deps_lower = deps_text.lower()

        if not install_cmd:
            pip_install = True
            install_cmd = "python -m pip install --upgrade pip"
            context.add_explain(f"No lockfile or manifest found{scope_label}; using minimal pip setup")

        # Prefix commands for isolated lockfile managers
        cmd_prefix = ""
        if package_manager == "uv":
            cmd_prefix = "uv run "
        elif package_manager == "poetry":
            cmd_prefix = "poetry run "
        elif package_manager == "pipenv":
            cmd_prefix = "pipenv run "

        if "fastapi" in deps_lower:
            framework = "FastAPI"
        elif "streamlit" in deps_lower:
            framework = "Streamlit"
        elif "django" in deps_lower:
            framework = "Django"
        elif "flask" in deps_lower:
            framework = "Flask"

        if framework:
            context.add_explain(f"Detected Framework{scope_label}: {framework}")

        # 4. Test Runner, E2E Runner & Linter
        # A test step that collects nothing fails the job: pytest and, since Python 3.12, unittest
        # exit with status 5 when they find no tests.
        test_files = _python_test_files(indexer, base_dir, other_packages)
        pytest_style = any(_PYTEST_FILE_RE.match(posixpath.basename(f)) for f in test_files)
        setup_cfg_text = indexer.read_text(_join(base_dir, "setup.cfg")) or ""
        tox_text = indexer.read_text(_join(base_dir, "tox.ini")) or ""
        pytest_config = "\n".join(
            [
                indexer.read_text(_join(base_dir, "pytest.ini")) or "",
                pyproject_content if "[tool.pytest" in pyproject_content else "",
                setup_cfg_text if "[tool:pytest]" in setup_cfg_text else "",
                tox_text if "[pytest]" in tox_text else "",
            ]
        )
        pytest_installed = _has_pytest(installed)

        # `python -m pytest` puts the working directory on sys.path, so flat-layout
        # projects (app.py next to tests/) import cleanly; bare `pytest` does not.
        test_cmd: str | None = None
        unit_test_runner: str | None = None
        if (
            test_files
            and "django" in deps_lower
            and indexer.has_file(_join(base_dir, "manage.py"))
            and "pytest-django" not in installed
        ):
            test_cmd = "python manage.py test"
            context.add_explain(f"Detected Test Runner{scope_label}: django manage.py test")
        elif pytest_style or (test_files and _PYTEST_COLLECTION_RE.search(pytest_config)):
            test_cmd = "python -m pytest"
            unit_test_runner = "pytest"
            context.add_explain(f"Detected Test Runner{scope_label}: pytest")
            if not pytest_installed:
                if pip_install:
                    install_cmd += " pytest"
                    context.add_explain(f"pytest isn't in the installed dependencies{scope_label}; installing it")
                elif package_manager == "uv":
                    test_cmd = "uv run --with pytest python -m pytest"
                    context.add_explain(
                        f"pytest isn't in the installed dependencies{scope_label}; running it with 'uv run --with pytest'"
                    )
        elif any(
            _UNITTEST_FILE_RE.match(posixpath.basename(f)) and _unittest_discoverable(indexer, base_dir, f)
            for f in test_files
        ):
            test_cmd = "python -m unittest discover"
            context.add_explain(f"Detected Test Runner{scope_label}: unittest")
        else:
            context.add_explain(
                f"No Python tests for pytest or unittest to collect{scope_label} (test_*.py, *_test.py, or "
                "test*.py inside a package); skipping the test step"
            )

        def _has_py_under(sub: str) -> bool:
            prefix = f"{_join(base_dir, sub)}/"
            return any(f.startswith(prefix) and f.endswith(".py") for f in indexer.files)

        has_tests_e2e = _has_py_under("tests/e2e")
        has_e2e_dir = _has_py_under("e2e")
        e2e_test_runner: str | None = None
        e2e_cmd: str | None = None
        if has_tests_e2e:
            e2e_cmd = f"{cmd_prefix}python -m pytest tests/e2e"
        elif has_e2e_dir:
            e2e_cmd = f"{cmd_prefix}python -m pytest e2e"
        elif ("playwright" in deps_lower or indexer.has_file(_join(base_dir, "playwright.config.py"))) and any(
            "e2e" in f for f in test_files
        ):
            e2e_cmd = f"{cmd_prefix}python -m pytest -k e2e"
        if e2e_cmd:
            e2e_test_runner = "playwright"
            context.add_explain(f"Detected E2E Test Runner{scope_label}: playwright ({e2e_cmd})")

        # A linter runs only when the install puts it in the environment; tools that live only in
        # pre-commit hooks or an uninstalled requirements file aren't there.
        lint_cmd = None
        if "ruff" in installed:
            lint_cmd = "ruff check ."
            context.add_explain(f"Detected Linter{scope_label}: ruff")
        elif any(n == "flake8" or n.startswith("flake8-") for n in installed):
            lint_cmd = "flake8 ."
            context.add_explain(f"Detected Linter{scope_label}: flake8")
        else:
            configured = None
            if (
                "[tool.ruff" in pyproject_content
                or indexer.has_file(_join(base_dir, "ruff.toml"))
                or indexer.has_file(_join(base_dir, ".ruff.toml"))
            ):
                configured = "ruff"
            elif (
                indexer.has_file(_join(base_dir, ".flake8"))
                or "[flake8]" in setup_cfg_text
                or "[flake8]" in tox_text
                or "[tool.flake8]" in pyproject_content
            ):
                configured = "flake8"
            if configured:
                context.add_explain(
                    f"Skipping {configured}{scope_label}: it is configured but isn't in the dependencies the job "
                    f"installs (add it to the dev dependencies to lint in CI)"
                )

        if test_cmd and not test_cmd.startswith("uv run --with"):
            test_cmd = f"{cmd_prefix}{test_cmd}"
        if lint_cmd:
            lint_cmd = f"{cmd_prefix}{lint_cmd}"

        # 5. Service Container Inference from dependencies (excluding purely mock packages)
        deps_clean, found_mocks = _strip_python_mock_deps(deps_lower)
        service_source = "python dependencies" if base_dir == "." else f"{base_dir}/python dependencies"

        has_real_postgres = any(db in deps_clean for db in ["psycopg", "asyncpg", "postgresql", "pgvector"])
        if has_real_postgres:
            if not any(s.name == "postgres" and s.package_path == pkg_path for s in context.services):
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
                        source_file=service_source,
                        package_path=pkg_path,
                    )
                )
                context.add_explain(
                    f"Inferred Backing Service{scope_label}: PostgreSQL 16 (via python postgres client)"
                )
        elif any(
            m in {"testing.postgresql", "testing-postgresql", "testing_postgresql", "pgmock"} for m in found_mocks
        ):
            context.add_explain(f"Filtered mock postgres dependency from backing services{scope_label}")

        has_real_redis = any(r in deps_clean for r in ["redis", "aioredis", "celery"])
        if has_real_redis:
            if not any(s.name == "redis" and s.package_path == pkg_path for s in context.services):
                context.services.append(
                    ServiceRequirement(
                        name="redis",
                        image="redis:7-alpine",
                        ports=[6379],
                        env={},
                        source_file=service_source,
                        package_path=pkg_path,
                    )
                )
                context.add_explain(f"Inferred Backing Service{scope_label}: Redis 7 (via python redis client/celery)")
        elif any(m in {"fakeredis", "mockredispy"} for m in found_mocks):
            context.add_explain(f"Filtered mock redis dependency from backing services{scope_label}")

        has_real_mongo = any(m in deps_clean for m in ["pymongo", "motor", "mongoengine", "beanie"])
        if has_real_mongo:
            if not any(s.name == "mongodb" and s.package_path == pkg_path for s in context.services):
                context.services.append(
                    ServiceRequirement(
                        name="mongodb",
                        image="mongo:7",
                        ports=[27017],
                        env={},
                        source_file=service_source,
                        package_path=pkg_path,
                    )
                )
                context.add_explain(f"Inferred Backing Service{scope_label}: MongoDB 7 (via python mongo client)")
        elif any(m in {"mongomock"} for m in found_mocks):
            context.add_explain(f"Filtered mock mongodb dependency from backing services{scope_label}")

        lang_ctx = LanguageContext(
            language="python",
            runtime_version=runtime_version,
            version_source=version_source,
            version_range=version_range,
            package_manager=package_manager,
            install_cmd=install_cmd,
            test_cmd=test_cmd,
            lint_cmd=lint_cmd,
            unit_test_runner=unit_test_runner,
            e2e_test_runner=e2e_test_runner,
            e2e_cmd=e2e_cmd,
            working_dir=base_dir,
            framework=framework,
            confidence=0.98 if version_source != "default" else 0.85,
            matrix_versions=list(matrix_versions),
            cache_dependency_path=cache_dependency_path,
            is_workspace_root=is_workspace_root,
        )

        if add_language_ctx:
            context.languages.append(lang_ctx)

        should_add_pkg = add_monorepo_pkg if add_monorepo_pkg is not None else (base_dir != ".")
        if should_add_pkg:
            context.monorepo_packages.append(
                MonorepoPackage(
                    name=base_dir,
                    path=base_dir,
                    language="python",
                    package_manager=package_manager,
                    runtime_version=runtime_version,
                    version_source=version_source,
                    version_range=version_range,
                    install_cmd=install_cmd,
                    build_cmd=None,
                    test_cmd=test_cmd,
                    lint_cmd=lint_cmd,
                    unit_test_runner=unit_test_runner,
                    e2e_test_runner=e2e_test_runner,
                    e2e_cmd=e2e_cmd,
                    framework=framework,
                    cache_dependency_path=cache_dependency_path,
                    matrix_versions=list(matrix_versions),
                )
            )

        return lang_ctx

    def analyze(self, indexer: RepoIndexer, context: ProjectContext) -> None:
        context.add_explain("Analyzing Python ecosystem...")

        topo = discover_monorepo_topology(indexer)
        py_sub_dirs = topo.packages_by_lang.get("python", [])
        if topo.is_monorepo:
            context.is_monorepo = True

        has_root = _has_root_python(indexer, py_sub_dirs)
        root_lockfile = self._detect_root_lockfile(indexer)

        # Resolve optional root .python-version / .tool-versions even when no root package exists
        root_version: tuple[str, str] | None = None
        if indexer.has_file(".python-version"):
            raw = indexer.read_text(".python-version") or ""
            match = re.search(r"(\d+\.\d+)", raw.strip())
            if match:
                root_version = (match.group(1), ".python-version")
        elif indexer.has_file(".tool-versions"):
            raw = indexer.read_text(".tool-versions") or ""
            match = re.search(r"python\s+(\d+\.\d+)", raw)
            if match:
                root_version = (match.group(1), ".tool-versions")

        if has_root:
            virtual_root = bool(py_sub_dirs) and _is_virtual_uv_workspace(indexer, py_sub_dirs)
            if virtual_root:
                context.add_explain(
                    "Root pyproject.toml is a uv workspace with no [project] or tests of its own; "
                    "the members get jobs and the root gets none"
                )
            root_ctx = self._analyze_python_dir(
                indexer,
                context,
                ".",
                add_language_ctx=True,
                add_monorepo_pkg=False,
                is_workspace_root=virtual_root,
                other_packages=py_sub_dirs,
            )
            if root_version is None:
                root_version = (root_ctx.runtime_version, root_ctx.version_source)
            for sub_dir in py_sub_dirs:
                self._analyze_python_dir(
                    indexer,
                    context,
                    sub_dir,
                    add_language_ctx=False,
                    add_monorepo_pkg=True,
                    root_version=root_version,
                    root_lockfile=root_lockfile,
                    other_packages=py_sub_dirs,
                )
        else:
            if _has_root_scripts(indexer, py_sub_dirs):
                context.add_explain(
                    "Found Python files but no pyproject.toml, requirements.txt, setup.py, Pipfile or test files "
                    "at the repository root; skipping the root Python job"
                )
            for idx, sub_dir in enumerate(py_sub_dirs):
                self._analyze_python_dir(
                    indexer,
                    context,
                    sub_dir,
                    add_language_ctx=(idx == 0),
                    add_monorepo_pkg=True,
                    is_workspace_root=None,
                    root_version=root_version,
                    root_lockfile=root_lockfile,
                    other_packages=py_sub_dirs,
                )
