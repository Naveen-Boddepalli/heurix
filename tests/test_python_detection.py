"""
Python CI that failed on its first run in real repositories: test steps that collected nothing
(pytest and, since Python 3.12, unittest exit with status 5), Python jobs for stray scripts,
`uv sync --all-groups` installing groups that can't coexist, linters the job never installed,
and requirement files whose `-r` includes weren't followed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from cli_runner import CliRunner
from heurix.cli import app
from heurix.core.context import LanguageContext, MonorepoPackage, ProjectContext
from heurix.detectors import analyze_repository
from heurix.synthesizers.github_actions import GitHubActionsSynthesizer

TEST_FILE = "def test_ok():\n    assert True\n"


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _py(root: Path) -> LanguageContext:
    context = analyze_repository(root)
    langs = context.get_languages("python")
    assert len(langs) == 1, context.explain_log
    return langs[0]


def _pkg(context: ProjectContext, path: str) -> MonorepoPackage:
    return next(p for p in context.monorepo_packages if p.path == path)


def _explained(context: ProjectContext, text: str) -> bool:
    return any(text in line for line in context.explain_log)


def _ci(root: Path) -> dict[str, Any]:
    rendered = GitHubActionsSynthesizer().synthesize(analyze_repository(root))[".github/workflows/ci.yml"]
    return YAML(typ="safe").load(rendered)


def _regenerate(root: Path) -> tuple[dict[str, Any], str]:
    res = CliRunner().invoke(app, ["generate", "--path", str(root), "--yes", "--no-explain", "--no-k8s"])
    assert res.exit_code == 0, res.stdout
    ci = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    return YAML(typ="safe").load(ci), res.stdout


# --- A2: test steps that collect nothing ---------------------------------------------------------


def test_no_test_files_means_no_test_step(tmp_path: Path):
    # The voting app's Flask service: `python -m unittest discover` exited 5 with no tests.
    root = _write(tmp_path, {"requirements.txt": "flask\n", "app.py": "from flask import Flask\n"})
    py = _py(root)
    assert py.test_cmd is None
    assert py.install_cmd == "pip install -r requirements.txt"
    assert _explained(analyze_repository(root), "skipping the test step")
    steps = _ci(root)["jobs"]["test"]["steps"]
    assert not any(str(s.get("name", "")).startswith("Run tests") for s in steps)


def test_tests_dir_without_python_tests_is_not_a_python_job(tmp_path: Path):
    # nlohmann/json and redis: `tests/` holds C++ or Tcl, and a helper script made a pytest job.
    root = _write(
        tmp_path,
        {
            "CMakeLists.txt": "project(demo)\n",
            "tests/src/unit.cpp": "int main() {}\n",
            "tests/helpers/util.tcl": "proc x {} {}\n",
            "tools/amalgamate.py": "print('build helper')\n",
        },
    )
    context = analyze_repository(root)
    assert context.get_languages("python") == []
    assert _explained(context, "skipping the root Python job")


def test_standalone_test_script_outside_a_package_is_not_collected(tmp_path: Path):
    # redis: modules/vector-sets/test.py is a script; unittest only descends into packages.
    root = _write(tmp_path, {"Makefile": "all:\n", "modules/vector-sets/test.py": "print('run me')\n"})
    assert analyze_repository(root).get_languages("python") == []


def test_scripts_beside_a_package_add_no_root_job(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "seed-data/make-data.py": "print('seed')\n",
            "services/api/requirements.txt": "pytest\n",
            "services/api/tests/test_api.py": TEST_FILE,
        },
    )
    context = analyze_repository(root)
    assert [p.path for p in context.monorepo_packages] == ["services/api"]
    assert _pkg(context, "services/api").test_cmd == "python -m pytest"
    assert all(lang.working_dir != "." for lang in context.get_languages("python"))


def test_workspace_root_does_not_count_member_tests(tmp_path: Path):
    # full-stack-fastapi-template: the uv workspace root ran `unittest discover` on backend's tests.
    root = _write(
        tmp_path,
        {
            "uv.lock": "",
            "pyproject.toml": '[project]\nname = "root"\n\n[tool.uv.workspace]\nmembers = ["backend"]\n',
            "backend/pyproject.toml": (
                '[project]\nname = "app"\ndependencies = ["fastapi"]\n\n[dependency-groups]\ndev = ["pytest"]\n'
            ),
            "backend/tests/test_main.py": TEST_FILE,
        },
    )
    context = analyze_repository(root)
    assert _py(root).test_cmd is None
    assert _pkg(context, "backend").test_cmd == "uv run python -m pytest"


def test_scripts_only_repository_is_reported_empty(tmp_path: Path):
    _write(tmp_path, {"script.py": "print('hello')\n"})
    res = CliRunner().invoke(app, ["generate", "--path", str(tmp_path), "--yes", "--no-k8s"])
    assert res.exit_code == 0
    assert "No language manifests, test files or Dockerfiles" in " ".join(res.stdout.split())
    assert not (tmp_path / ".github/workflows/ci.yml").exists()


def test_pytest_is_installed_when_the_tests_need_it(tmp_path: Path):
    py = _py(_write(tmp_path, {"requirements.txt": "requests\n", "tests/test_api.py": TEST_FILE}))
    assert py.test_cmd == "python -m pytest"
    assert py.install_cmd == "pip install -r requirements.txt pytest"


def test_bare_tests_get_pytest_with_minimal_pip(tmp_path: Path):
    py = _py(_write(tmp_path, {"app.py": "x = 1\n", "test_app.py": TEST_FILE}))
    assert py.install_cmd == "python -m pip install --upgrade pip pytest"
    assert py.test_cmd == "python -m pytest"


def test_uv_project_without_pytest_runs_it_with_uv(tmp_path: Path):
    py = _py(
        _write(
            tmp_path,
            {"uv.lock": "", "pyproject.toml": '[project]\nname = "app"\ndependencies = []\n', "test_x.py": TEST_FILE},
        )
    )
    assert py.install_cmd == "uv sync --frozen"
    assert py.test_cmd == "uv run --with pytest python -m pytest"


def test_unittest_tests_inside_a_package(tmp_path: Path):
    py = _py(
        _write(
            tmp_path,
            {"requirements.txt": "requests\n", "app/__init__.py": "", "app/tests.py": "import unittest\n"},
        )
    )
    assert py.test_cmd == "python -m unittest discover"
    assert py.install_cmd == "pip install -r requirements.txt"


def test_pytest_config_with_custom_file_names(tmp_path: Path):
    py = _py(
        _write(
            tmp_path,
            {
                "requirements.txt": "pytest\n",
                "pytest.ini": "[pytest]\npython_files = tests.py check_*.py\n",
                "app/tests.py": TEST_FILE,
            },
        )
    )
    assert py.test_cmd == "python -m pytest"


def test_django_uses_manage_py_without_pytest_django(tmp_path: Path):
    files = {
        "requirements.txt": "django>=5.2\n",
        "manage.py": "import django\n",
        "shop/__init__.py": "",
        "shop/tests.py": "from django.test import TestCase\n",
    }
    assert _py(_write(tmp_path / "plain", files)).test_cmd == "python manage.py test"
    with_plugin = {**files, "requirements.txt": "django>=5.2\npytest-django\n", "shop/test_views.py": TEST_FILE}
    assert _py(_write(tmp_path / "plugin", with_plugin)).test_cmd == "python -m pytest"


def test_e2e_needs_python_files(tmp_path: Path):
    # A Playwright suite in TypeScript next to a Python backend isn't a pytest E2E job.
    py = _py(
        _write(
            tmp_path,
            {
                "requirements.txt": "pytest\npytest-playwright\n",
                "tests/test_unit.py": TEST_FILE,
                "e2e/login.spec.ts": "test('x', () => {})\n",
            },
        )
    )
    assert py.e2e_cmd is None
    assert py.e2e_test_runner is None


# --- A3: dependency groups ----------------------------------------------------------------------

DRF_PYPROJECT = """
[build-system]
requires = ["setuptools>=77"]
build-backend = "setuptools.build_meta"

[project]
name = "djangorestframework"
requires-python = ">=3.10"
dependencies = ["django>=5.2"]

[dependency-groups]
dev = [{ include-group = "test" }]
test = ["pytest==9.*", "pytest-django>=4.5.2,<5"]
django52 = ["django>=5.2,<6.0"]
django60 = ["django>=6.0,<6.1"]

[tool.flake8]
max-line-length = 120
"""


def test_dependency_groups_without_uv_install_with_pip(tmp_path: Path):
    # django-rest-framework: `[dependency-groups]` is a packaging standard, not a uv signal.
    # `uv sync` can't lock DRF at all, because its django52/django60 groups conflict.
    root = _write(tmp_path, {"pyproject.toml": DRF_PYPROJECT, "tests/test_views.py": TEST_FILE})
    py = _py(root)
    assert py.package_manager == "pip"
    assert py.install_cmd == "python -m pip install --upgrade pip && pip install -e . --group dev --group test"
    assert "django52" not in py.install_cmd
    assert py.test_cmd == "python -m pytest"
    assert py.cache_dependency_path == "pyproject.toml"


def test_uv_installs_default_test_and_lint_groups_not_all(tmp_path: Path):
    py = _py(
        _write(
            tmp_path,
            {
                "uv.lock": "",
                "pyproject.toml": """
[project]
name = "lib"
dependencies = []

[project.optional-dependencies]
email = ["email-validator"]

[dependency-groups]
dev = ["pytest"]
docs = ["mkdocs"]
linting = ["ruff"]
""",
                "tests/test_lib.py": TEST_FILE,
            },
        )
    )
    assert py.install_cmd == "uv sync --frozen --all-extras --group linting"
    assert py.lint_cmd == "uv run ruff check ."
    assert "--all-groups" not in py.install_cmd


def test_uv_honours_default_groups_and_conflicts(tmp_path: Path):
    py = _py(
        _write(
            tmp_path,
            {
                "uv.lock": "",
                "pyproject.toml": """
[project]
name = "lib"
dependencies = []

[project.optional-dependencies]
cpu = ["torch"]
gpu = ["torch-cuda"]
http = ["httpx"]

[dependency-groups]
tests = ["pytest"]
lint = ["ruff"]

[tool.uv]
default-groups = ["tests"]
conflicts = [[{ extra = "cpu" }, { extra = "gpu" }], [{ group = "lint" }, { group = "tests" }]]
""",
                "test_lib.py": TEST_FILE,
            },
        )
    )
    assert py.install_cmd == "uv sync --frozen --extra http"
    assert py.test_cmd == "uv run python -m pytest"
    assert py.lint_cmd is None


def test_uv_default_groups_all_needs_no_flags(tmp_path: Path):
    py = _py(
        _write(
            tmp_path,
            {
                "uv.lock": "",
                "pyproject.toml": (
                    '[project]\nname = "lib"\n\n[dependency-groups]\ntest = ["pytest"]\n\n'
                    '[tool.uv]\ndefault-groups = "all"\n'
                ),
                "test_lib.py": TEST_FILE,
            },
        )
    )
    assert py.install_cmd == "uv sync --frozen"
    assert py.test_cmd == "uv run python -m pytest"


def test_uv_adds_the_group_that_has_pytest(tmp_path: Path):
    # pydantic-core keeps pytest in `testing-extra`; uv installs only `dev` by default.
    py = _py(
        _write(
            tmp_path,
            {
                "uv.lock": "",
                "pyproject.toml": """
[project]
name = "core"

[dependency-groups]
dev = ["maturin"]
testing-extra = [{ include-group = "dev" }, "hypothesis", "pytest"]
""",
                "tests/test_core.py": TEST_FILE,
            },
        )
    )
    assert py.install_cmd == "uv sync --frozen --group testing-extra"
    assert py.test_cmd == "uv run python -m pytest"


def test_uv_legacy_dev_dependencies_count_as_installed(tmp_path: Path):
    py = _py(
        _write(
            tmp_path,
            {
                "pyproject.toml": '[project]\nname = "app"\n\n[tool.uv]\ndev-dependencies = ["pytest", "ruff"]\n',
                "test_app.py": TEST_FILE,
            },
        )
    )
    assert py.install_cmd == "uv sync"
    assert py.test_cmd == "uv run python -m pytest"
    assert py.lint_cmd == "uv run ruff check ."


# --- A4: linters that aren't installed ----------------------------------------------------------


def test_flake8_only_in_pre_commit_is_skipped(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "pyproject.toml": DRF_PYPROJECT,
            ".pre-commit-config.yaml": "repos:\n- repo: https://github.com/PyCQA/flake8\n  hooks:\n  - id: flake8\n",
            "tests/test_views.py": TEST_FILE,
        },
    )
    assert _py(root).lint_cmd is None
    assert _explained(analyze_repository(root), "Skipping flake8: it is configured but isn't in the dependencies")


def test_ruff_config_without_ruff_installed_is_skipped(tmp_path: Path):
    root = _write(
        tmp_path,
        {"requirements.txt": "flask\n", "ruff.toml": "line-length = 100\n", "tests/test_app.py": TEST_FILE},
    )
    assert _py(root).lint_cmd is None
    assert _explained(analyze_repository(root), "Skipping ruff")


@pytest.mark.parametrize(
    ("requirements", "lint"),
    [("ruff==0.14.0\n", "ruff check ."), ("flake8-bugbear\n", "flake8 .")],
)
def test_installed_linter_runs(tmp_path: Path, requirements: str, lint: str):
    root = _write(
        tmp_path, {"requirements.txt": "flask\n", "requirements-dev.txt": requirements, "test_a.py": TEST_FILE}
    )
    assert _py(root).lint_cmd == lint


def test_poetry_optional_group_is_not_installed(tmp_path: Path):
    py = _py(
        _write(
            tmp_path,
            {
                "poetry.lock": "",
                "pyproject.toml": """
[tool.poetry]
name = "app"
version = "0.1.0"

[tool.poetry.dependencies]
python = "^3.12"

[tool.poetry.group.test.dependencies]
pytest = "^8"

[tool.poetry.group.lint]
optional = true

[tool.poetry.group.lint.dependencies]
ruff = "^0.14"
""",
                "test_app.py": TEST_FILE,
            },
        )
    )
    assert py.test_cmd == "poetry run python -m pytest"
    assert py.lint_cmd is None


# --- A5: requirement includes --------------------------------------------------------------------


def test_requirement_includes_are_followed(tmp_path: Path):
    # wagtail/bakerydemo: requirements.txt -> requirements/production.txt -> base.txt (Django).
    root = _write(
        tmp_path,
        {
            "requirements.txt": "-r requirements/production.txt\n",
            "requirements/production.txt": "-r base.txt\ngunicorn\n",
            "requirements/base.txt": "Django>=5.2,<5.3\n-r production.txt  # cycle\n",
            "requirements/development.txt": "-r base.txt\nruff==0.14.0\n",
            "runtime.txt": "python-3.12.1\n",
            "manage.py": "import django\n",
            "bakerydemo/__init__.py": "",
            "bakerydemo/base/__init__.py": "",
            "bakerydemo/base/tests/__init__.py": "",
            "bakerydemo/base/tests/test_home_page.py": "from django.test import TestCase\n",
        },
    )
    py = _py(root)
    assert py.framework == "Django"
    assert py.test_cmd == "python manage.py test"
    assert py.install_cmd == "pip install -r requirements.txt -r requirements/development.txt"
    assert py.lint_cmd == "ruff check ."
    assert (py.runtime_version, py.version_source) == ("3.12", "runtime.txt")


def test_dev_requirements_already_included_are_not_repeated(tmp_path: Path):
    py = _py(
        _write(
            tmp_path,
            {
                "requirements.txt": "-r requirements-test.txt\nflask\n",
                "requirements-test.txt": "pytest\n",
                "test_app.py": TEST_FILE,
            },
        )
    )
    assert py.install_cmd == "pip install -r requirements.txt"
    assert py.test_cmd == "python -m pytest"


def test_constraints_install_nothing(tmp_path: Path):
    py = _py(
        _write(
            tmp_path,
            {
                "requirements.txt": "-c constraints.txt\nflask\n",
                "constraints.txt": "ruff==0.14\n",
                "test_a.py": TEST_FILE,
            },
        )
    )
    assert py.lint_cmd is None


# --- Installs that couldn't work --------------------------------------------------------------


def test_pip_editable_install_caches_on_pyproject(tmp_path: Path):
    # Without requirements.txt, `cache: pip` alone makes setup-python look for one and fail.
    root = _write(
        tmp_path,
        {
            "pyproject.toml": '[project]\nname = "lib"\n\n[project.optional-dependencies]\ntest = ["pytest"]\n',
            "tests/test_lib.py": TEST_FILE,
        },
    )
    steps = _ci(root)["jobs"]["test"]["steps"]
    setup = next(s for s in steps if "actions/setup-python" in str(s.get("uses", "")))
    assert setup["with"]["cache"] == "pip"
    assert setup["with"]["cache-dependency-path"] == "pyproject.toml"
    install = next(s for s in steps if s.get("name") == "Install dependencies")
    assert install["run"] == "pip install -e '.[test]'"


def test_setup_py_project_is_installed(tmp_path: Path):
    py = _py(_write(tmp_path, {"setup.py": "from setuptools import setup\nsetup()\n", "tests/test_a.py": TEST_FILE}))
    assert py.install_cmd == "pip install -e . pytest"
    assert py.cache_dependency_path == "setup.py"


SETUP_PY = {"setup.py": "from setuptools import setup\nsetup()\n", "tests/test_a.py": TEST_FILE}


def test_requirements_file_with_pytest_is_installed_for_a_package(tmp_path: Path):
    # celery/celery: setup.py, with the test tools and optional backends in requirements/*.txt.
    files = {
        "requirements/dev.txt": "pytest\nsphinx\n",
        "requirements/test.txt": "-r base.txt\nfreezegun\n-r extras/mongodb.txt\n",
        "requirements/base.txt": "pytest==9.1.1\nruff\n",
        "requirements/extras/mongodb.txt": "pymongo\n",
    }
    root = _write(tmp_path, {**SETUP_PY, **files})
    py = _py(root)
    assert py.install_cmd == "pip install -e . -r requirements/test.txt"
    assert py.lint_cmd == "ruff check ."
    # Optional backends in a test file don't start databases in CI.
    assert analyze_repository(root).services == []


SETUP_CFG = """[metadata]
name = channels

[options]
install_requires =
    Django>=5.2

[options.extras_require]
daphne =
    daphne>=4
tests =
    pytest
    # comment
    ruff
"""
BUILD_ONLY = '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n'


def test_setup_cfg_package_is_installed_with_its_test_extra(tmp_path: Path):
    # django/channels: pyproject.toml only names the build backend; setup.cfg describes the package.
    files = {"pyproject.toml": BUILD_ONLY, "setup.cfg": SETUP_CFG, "tests/test_a.py": TEST_FILE}
    py = _py(_write(tmp_path, files))
    assert py.install_cmd == "pip install -e '.[tests]'"
    assert py.lint_cmd == "ruff check ."


@pytest.mark.parametrize("setup_cfg", ["[flake8]\nmax-line-length = 100\n", "not an ini file"])
def test_setup_cfg_without_a_package_is_not_installed(tmp_path: Path, setup_cfg: str):
    files = {"pyproject.toml": BUILD_ONLY, "setup.cfg": setup_cfg, "tests/test_a.py": TEST_FILE}
    assert _py(_write(tmp_path, files)).install_cmd == "python -m pip install --upgrade pip pytest"


def test_setup_cfg_without_a_test_extra_installs_the_package_and_pytest(tmp_path: Path):
    setup_cfg = SETUP_CFG.split("tests =")[0]
    files = {"pyproject.toml": BUILD_ONLY, "setup.cfg": setup_cfg, "tests/test_a.py": TEST_FILE}
    assert _py(_write(tmp_path, files)).install_cmd == "pip install -e . pytest"


@pytest.mark.parametrize(
    ("extras", "install"),
    [
        ('bpython = ["bpython"]\ns3 = ["boto3"]', "pip install -e . pytest"),
        ('docs = ["sphinx"]\ntests = ["pytest"]', "pip install -e '.[tests]'"),
        ('docs = ["sphinx"]\nqa = ["pytest>=8"]', "pip install -e '.[qa]'"),
        ('s3 = ["boto3"]\nall = ["boto3"]', "pip install -e '.[all]' pytest"),
        ('test = ["pytest"]\ndev = ["ruff", "pytest"]', "pip install -e '.[dev]'"),
    ],
)
def test_only_an_extra_for_testing_is_installed(tmp_path: Path, extras: str, install: str):
    # scrapy/scrapy: the first extra is bpython, an interactive shell.
    pyproject = f'[project]\nname = "a"\nversion = "1"\n[project.optional-dependencies]\n{extras}\n'
    assert _py(_write(tmp_path, {"pyproject.toml": pyproject, "tests/test_a.py": TEST_FILE})).install_cmd == install


def test_requirements_file_without_pytest_is_not_guessed_at(tmp_path: Path):
    py = _py(_write(tmp_path, {**SETUP_PY, "requirements-dev.txt": "sphinx\n"}))
    assert py.install_cmd == "pip install -e . pytest"


def test_pyproject_with_its_own_pytest_ignores_requirements_files(tmp_path: Path):
    pyproject = '[project]\nname = "a"\nversion = "1"\n[project.optional-dependencies]\ntest = ["pytest"]\n'
    files = {"pyproject.toml": pyproject, "tests/test_a.py": TEST_FILE, "requirements-test.txt": "pytest\n"}
    assert _py(_write(tmp_path, files)).install_cmd == "pip install -e '.[test]'"


def test_new_test_requirements_are_not_drift_in_an_existing_workflow(tmp_path: Path):
    root = _write(tmp_path, SETUP_PY)
    CliRunner().invoke(app, ["generate", "--path", str(root), "--yes"])
    _write(root, {"requirements/test.txt": "pytest\n"})
    result = CliRunner().invoke(app, ["check", "--path", str(root)])
    assert result.exit_code == 0, result.output


# --- Upgrading a workflow an earlier Heurix generated -------------------------------------------

OLD_PY_WORKFLOW = """name: CI
on:
  push:
    branches: [main]
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 60
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Set up Python 3.12
        uses: actions/setup-python@v7.1.0
        with:
          python-version: '3.12'
          cache: pip
          cache-dependency-path: requirements.txt
      - name: Install dependencies
        run: pip install -r requirements.txt
{extra}      - name: Lint code (python)
        run: ruff check .
      - name: Run tests (python)
        run: {test_run}
"""


def _old_py_repo(root: Path, *, test_run: str = "python -m unittest discover", extra: str = "") -> Path:
    return _write(
        root,
        {
            "requirements.txt": "flask\n",
            "ruff.toml": "line-length = 100\n",
            "app.py": "x = 1\n",
            ".github/workflows/ci.yml": OLD_PY_WORKFLOW.format(test_run=test_run, extra=extra),
        },
    )


def test_old_test_and_lint_steps_with_nothing_to_run_are_removed(tmp_path: Path):
    doc, out = _regenerate(_old_py_repo(tmp_path))
    names = [s.get("name") for s in doc["jobs"]["test"]["steps"]]
    assert "Run tests (python)" not in names
    assert "Lint code (python)" not in names
    assert "Install dependencies" in names
    flat = " ".join(out.split())
    assert "steps['Run tests (python)']: removed (no Python tests for it to collect" in flat
    assert "steps['Lint code (python)']: removed (the job doesn't install the linter" in flat


def test_hand_edited_and_preserved_old_steps_are_kept(tmp_path: Path):
    doc, _ = _regenerate(_old_py_repo(tmp_path / "edited", test_run="python -m pytest -x scripts/"))
    assert "Run tests (python)" in [s.get("name") for s in doc["jobs"]["test"]["steps"]]

    root = _old_py_repo(tmp_path / "preserved")
    ci = root / ".github/workflows/ci.yml"
    ci.write_text(
        ci.read_text(encoding="utf-8").replace(
            "      - name: Run tests (python)", "      # @heurix:preserve\n      - name: Run tests (python)"
        ),
        encoding="utf-8",
    )
    doc, _ = _regenerate(root)
    assert "Run tests (python)" in [s.get("name") for s in doc["jobs"]["test"]["steps"]]


def test_old_test_step_is_updated_when_tests_exist(tmp_path: Path):
    root = _old_py_repo(tmp_path)
    _write(root, {"tests/test_app.py": TEST_FILE})
    doc, _ = _regenerate(root)
    test_steps = [s for s in doc["jobs"]["test"]["steps"] if s.get("name") == "Run tests (python)"]
    assert [s["run"] for s in test_steps] == ["python -m pytest"]


def test_install_only_job_is_renamed_when_a_language_is_added(tmp_path: Path):
    root = _write(tmp_path, {"requirements.txt": "flask\n", "app.py": "x = 1\n"})
    doc, _ = _regenerate(root)
    assert list(doc["jobs"]) == ["test"]
    _write(root, {"package.json": '{"name":"w","scripts":{"test":"vitest"}}', "package-lock.json": "{}"})
    doc, out = _regenerate(root)
    assert sorted(doc["jobs"]) == ["test-node", "test-python"]
    assert "jobs.test: renamed to jobs.test-python" in " ".join(out.split())


# --- pipenv ------------------------------------------------------------------------------------

PIPFILE = '[packages]\nrequests = "*"\n\n[dev-packages]\npytest = "*"\nruff = "*"\n'


def test_pipenv_installs_pipenv_and_dev_packages_and_runs_through_it(tmp_path: Path):
    # The job called `pipenv` without installing it, skipped [dev-packages] (pytest, ruff), and
    # ran the tests outside pipenv's virtualenv.
    root = _write(tmp_path, {"Pipfile": PIPFILE, "Pipfile.lock": "{}", "tests/test_api.py": TEST_FILE})
    py = _py(root)
    assert py.install_cmd == "pip install pipenv && pipenv install --deploy --dev"
    assert py.test_cmd == "pipenv run python -m pytest"
    assert py.lint_cmd == "pipenv run ruff check ."
    steps = _ci(root)["jobs"]["test"]["steps"]
    setup = next(s for s in steps if "actions/setup-python" in str(s.get("uses", "")))
    assert setup["with"]["cache"] == "pipenv"
    assert setup["with"]["cache-dependency-path"] == "Pipfile.lock"


def test_pipfile_without_lock_is_not_deployed_or_cached(tmp_path: Path):
    root = _write(tmp_path, {"Pipfile": PIPFILE, "test_api.py": TEST_FILE})
    assert _py(root).install_cmd == "pip install pipenv && pipenv install --dev"
    steps = _ci(root)["jobs"]["test"]["steps"]
    setup = next(s for s in steps if "actions/setup-python" in str(s.get("uses", "")))
    assert "cache" not in (setup.get("with") or {})
