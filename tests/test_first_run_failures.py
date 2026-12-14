"""
Generated CI that failed on its first run in real repositories: golangci-lint too old for the
module's Go version, setup-node caching with no lockfile, `bun test` instead of the package.json
script, and C/C++ commands that can't run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from heurix.cli import app
from heurix.detectors import analyze_repository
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


def _steps(doc: dict[str, Any], job: str) -> list[dict[str, Any]]:
    return doc["jobs"][job]["steps"]


def _lint_step(steps: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((s for s in steps if "golangci-lint-action" in str(s.get("uses", ""))), None)


# --- Go: golangci-lint ---------------------------------------------------------------------

GO_MOD = "module example.com/app\n\ngo 1.27.0\n\ntoolchain go1.27.4\n"


@pytest.mark.parametrize(
    ("name", "content"),
    [
        (".golangci.yml", 'version: "2"\nlinters:\n  enable:\n    - govet\n'),
        (".golangci.yaml", "version: 2  # migrated\n"),
        (".golangci.toml", 'version = "2"\n\n[linters]\ndefault = "standard"\n'),
        (".golangci.json", '{\n  "version": "2",\n  "linters": {"default": "standard"}\n}\n'),
    ],
)
def test_golangci_v2_config_gets_current_action_and_latest_linter(tmp_path: Path, name: str, content: str):
    # cli/cli and gin: `go 1.27` / `go 1.26` with a v2 config. golangci-lint v1.57 (built with
    # Go 1.22, and unable to read v2 configs) failed the lint step.
    doc = _ci(_write(tmp_path, {"go.mod": GO_MOD, "main.go": "package main\n", name: content}))
    lint = _lint_step(_steps(doc, "test"))
    assert lint is not None
    assert lint["uses"] == "golangci/golangci-lint-action@v9"
    assert lint["with"] == {"version": "latest"}


def test_no_golangci_config_means_no_lint_step(tmp_path: Path):
    root = _write(tmp_path, {"go.mod": GO_MOD, "main.go": "package main\n"})
    context = analyze_repository(root)
    assert context.get_language("go").lint_cmd is None
    assert any("No golangci-lint config" in line for line in context.explain_log)
    assert _lint_step(_steps(_ci(root), "test")) is None


@pytest.mark.parametrize(
    "content",
    [
        "linters:\n  enable:\n    - govet\n",
        # `version` nested under another key isn't the config format version.
        'run:\n  version: "2"\n',
        "",
    ],
)
def test_v1_format_config_skips_lint_and_says_how_to_migrate(tmp_path: Path, content: str):
    root = _write(tmp_path, {"go.mod": GO_MOD, "main.go": "package main\n", ".golangci.yml": content})
    context = analyze_repository(root)
    assert context.get_language("go").lint_cmd is None
    assert any("golangci-lint migrate" in line for line in context.explain_log)
    assert _lint_step(_steps(_ci(root), "test")) is None


def test_root_golangci_config_applies_to_nested_modules(tmp_path: Path):
    # cli/cli: script/ghmock is its own module, linted with the repository's root config.
    root = _write(
        tmp_path,
        {
            "go.mod": GO_MOD,
            "main.go": "package main\n",
            ".golangci.yml": 'version: "2"\n',
            "script/ghmock/go.mod": "module example.com/ghmock\n\ngo 1.27.0\n",
            "script/ghmock/main.go": "package main\n",
        },
    )
    doc = _ci(root)
    nested = [job for job in doc["jobs"] if job != "test-go" and job.startswith("test-")]
    assert nested, doc["jobs"].keys()
    lint = _lint_step(_steps(doc, nested[0]))
    assert lint is not None
    assert lint["with"] == {"version": "latest", "working-directory": "script/ghmock"}


def test_golangci_action_version_policy_applies(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "go.mod": GO_MOD,
            "main.go": "package main\n",
            ".golangci.yml": 'version: "2"\n',
            ".heurix.toml": '[ci.action_versions]\n"golangci/golangci-lint-action" = "v9.3.0"\n',
        },
    )
    assert _lint_step(_steps(_ci(root), "test"))["uses"] == "golangci/golangci-lint-action@v9.3.0"


# --- Node: setup-node cache needs a lockfile ---------------------------------------------------


def _pkg(scripts: dict[str, str] | None = None, **extra: Any) -> str:
    return json.dumps({"name": "app", "scripts": scripts or {"test": "mocha"}, **extra})


def _setup_node(doc: dict[str, Any], job: str = "test") -> dict[str, Any]:
    return next(s for s in _steps(doc, job) if "actions/setup-node" in str(s.get("uses", "")))


def test_npm_without_lockfile_has_no_cache(tmp_path: Path):
    # expressjs/express and firebase/friendlyeats-web commit no lockfile; `cache: npm` made
    # setup-node fail with "Dependencies lock file is not found".
    doc = _ci(_write(tmp_path, {"package.json": _pkg()}))
    setup = _setup_node(doc)
    assert "cache" not in setup["with"]
    assert "cache-dependency-path" not in setup["with"]
    assert any(s.get("run") == "npm install" for s in _steps(doc, "test"))


def test_npm_subpackage_without_lockfile_has_no_cache(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "nextjs-start/package.json": _pkg({"build": "next build"}, dependencies={"next": "16"}),
            "reactfire-end/package.json": _pkg({"build": "vite build"}),
        },
    )
    doc = _ci(root)
    for job in doc["jobs"]:
        assert "cache" not in _setup_node(doc, job)["with"], job


@pytest.mark.parametrize(
    ("lockfile", "cache"),
    [("package-lock.json", "npm"), ("yarn.lock", "yarn"), ("pnpm-lock.yaml", "pnpm")],
)
def test_lockfile_keeps_cache(tmp_path: Path, lockfile: str, cache: str):
    doc = _ci(_write(tmp_path, {"package.json": _pkg(), lockfile: ""}))
    setup = _setup_node(doc)
    assert setup["with"]["cache"] == cache
    assert setup["with"]["cache-dependency-path"] == lockfile


# --- Bun: run the package.json test script -----------------------------------------------------


@pytest.mark.parametrize("lockfile", ["bun.lock", "bun.lockb"])
def test_bun_runs_the_test_script_not_the_builtin_runner(tmp_path: Path, lockfile: str):
    # fastapi/full-stack-fastapi-template: "test": "bunx playwright test" ran under `bun test`.
    root = _write(
        tmp_path,
        {"package.json": _pkg({"test": "bunx playwright test", "build": "vite build"}), lockfile: ""},
    )
    node = analyze_repository(root).get_language("node")
    assert node.test_cmd is None and node.e2e_cmd == "bun run test"
    runs = [s.get("run") for s in _steps(_ci(root), "test")]
    assert "bun run test" in runs
    assert "bun test" not in runs


def test_other_package_managers_keep_their_test_shorthand(tmp_path: Path):
    root = _write(tmp_path, {"package.json": _pkg({"test": "vitest run"}), "pnpm-lock.yaml": ""})
    assert analyze_repository(root).get_language("node").test_cmd == "pnpm test"


# --- C / C++: a build system and runnable clang-tidy -------------------------------------------


def test_c_fixture_without_build_system_gets_no_cpp_job(tmp_path: Path):
    # simonw/datasette: tests/ext.c (a SQLite extension fixture) produced `cmake -S .` with no
    # CMakeLists.txt.
    root = _write(
        tmp_path,
        {
            "pyproject.toml": '[project]\nname = "app"\ndependencies = ["pytest"]\n',
            "app/__init__.py": "",
            "tests/test_app.py": "def test_ok():\n    pass\n",
            "tests/ext.c": "int main(void) { return 0; }\n",
        },
    )
    context = analyze_repository(root)
    assert context.get_language("cpp") is None
    assert any("no CMakeLists.txt, Makefile" in line for line in context.explain_log)
    assert all("cmake" not in str(s.get("run", "")) for job in _ci(root)["jobs"].values() for s in job["steps"])


def test_makefile_with_c_sources_still_builds(tmp_path: Path):
    # redis/redis: a root Makefile and src/*.c.
    root = _write(tmp_path, {"Makefile": "all:\n\tcc -o app src/app.c\n", "src/app.c": "int main(void){return 0;}\n"})
    cpp = analyze_repository(root).get_language("cpp")
    assert cpp is not None
    assert (cpp.build_cmd, cpp.test_cmd) == ("make", "make test")


def test_cmake_clang_tidy_uses_run_clang_tidy_after_exporting_compile_commands(tmp_path: Path):
    # fmtlib/fmt and nlohmann/json: `clang-tidy -p build` with no files exits with
    # "no input files specified".
    root = _write(
        tmp_path,
        {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\nproject(demo CXX)\n",
            ".clang-tidy": "Checks: 'bugprone-*'\n",
            "src/main.cpp": "int main() { return 0; }\n",
        },
    )
    runs = [s.get("run", "") for s in _steps(_ci(root), "test")]
    build = next(r for r in runs if r.startswith("cmake -B build"))
    assert "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON" in build
    assert "run-clang-tidy -p build" in runs
    assert runs.index("run-clang-tidy -p build") > runs.index(build)
    assert any("clang-tidy" in r and "apt-get install" in r for r in runs)


def test_conan_with_clang_tidy_exports_compile_commands(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "CMakeLists.txt": "project(demo CXX)\n",
            "conanfile.txt": "[requires]\n",
            ".clang-tidy": "Checks: '*'\n",
            "main.cpp": "int main() { return 0; }\n",
        },
    )
    cpp = analyze_repository(root).get_language("cpp")
    assert cpp.lint_cmd == "run-clang-tidy -p build"
    assert "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON" in cpp.build_cmd


def test_clang_tidy_without_cmake_is_skipped(tmp_path: Path):
    root = _write(
        tmp_path,
        {"Makefile": "all:\n\tcc main.c\n", ".clang-tidy": "Checks: '*'\n", "main.c": "int main(void){return 0;}\n"},
    )
    context = analyze_repository(root)
    assert context.get_language("cpp").lint_cmd is None
    assert any("Skipping clang-tidy" in line for line in context.explain_log)


# --- Upgrading a workflow generated by Heurix 0.6.0 ---------------------------------------------

OLD_GO_WORKFLOW = """\
name: CI
on:
  push:
    branches: [main]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Set up Go 1.27
        uses: actions/setup-go@v7
        with:
          go-version: '1.27'
      - name: Download Go dependencies
        run: go mod download
{marker}      - name: Run golangci-lint
        uses: golangci/golangci-lint-action@v4
        with:
          version: {version}
      - name: Build (go)
        run: go build -v ./...
      - name: Run tests (go)
        run: go test -v -race -cover ./...
"""


def _regenerate(root: Path) -> tuple[dict[str, Any], str]:
    res = CliRunner().invoke(app, ["generate", "--path", str(root), "--yes", "--no-explain", "--no-k8s"])
    assert res.exit_code == 0, res.stdout
    ci = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    return YAML(typ="safe").load(ci), res.stdout


def _old_go_repo(root: Path, *, marker: str = "", version: str = "v1.57", config: str | None = None) -> Path:
    files = {
        "go.mod": GO_MOD,
        "main.go": "package main\n",
        ".github/workflows/ci.yml": OLD_GO_WORKFLOW.format(marker=marker, version=version),
    }
    if config is not None:
        files[".golangci.yml"] = config
    return _write(root, files)


def test_old_generated_golangci_step_is_removed_without_a_config(tmp_path: Path):
    doc, out = _regenerate(_old_go_repo(tmp_path))
    assert _lint_step(_steps(doc, "test")) is None
    assert "Run golangci-lint" in out and "removed" in out
    assert [s.get("run") for s in _steps(doc, "test")][-2:] == ["go build -v ./...", "go test -v -race ./..."]


def test_old_generated_golangci_step_is_upgraded_with_a_v2_config(tmp_path: Path):
    doc, _ = _regenerate(_old_go_repo(tmp_path, config='version: "2"\n'))
    lint = _lint_step(_steps(doc, "test"))
    assert lint is not None
    assert (lint["uses"], lint["with"]) == ("golangci/golangci-lint-action@v9", {"version": "latest"})


def test_preserved_golangci_step_is_kept(tmp_path: Path):
    doc, _ = _regenerate(_old_go_repo(tmp_path, marker="      # @heurix:preserve\n"))
    lint = _lint_step(_steps(doc, "test"))
    assert lint is not None
    assert lint["with"] == {"version": "v1.57"}


def test_hand_edited_golangci_step_is_kept(tmp_path: Path):
    # A version the user chose isn't Heurix's old output, so it stays as their own step.
    doc, _ = _regenerate(_old_go_repo(tmp_path, version="v1.64.8"))
    lint = _lint_step(_steps(doc, "test"))
    assert lint is not None
    assert lint["with"] == {"version": "v1.64.8"}
