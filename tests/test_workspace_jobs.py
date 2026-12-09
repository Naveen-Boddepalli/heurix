"""
Workspace-aware jobs and Node versions (A7, D1-D4 in the 0.6.0 real-repo run).

Vite got 300 jobs, most of them installing a test fixture and doing nothing else; ripgrep and
Axum compiled their Cargo workspace once per crate; the FastAPI template got a root uv job
with nothing to test; Hono's own library, at the root of its workspace, got no job; and
`engines` ranges such as `>=16.9.0` picked an end-of-life Node.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from heurix.cli import app
from heurix.core.drift import WorkspaceCoverage
from heurix.detectors.node_detector import WORKSPACE_JOB_THRESHOLD, _node_version_for_engines

runner = CliRunner()


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _pkg(name: str, scripts: dict[str, str] | None = None, **extra: Any) -> str:
    return json.dumps({"name": name, "version": "1.0.0", "scripts": scripts or {}, **extra})


def _generate(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    res = runner.invoke(app, ["generate", "--path", str(root), "--yes", "--no-explain", "--no-k8s"])
    assert res.exit_code == 0, res.stdout
    yaml = YAML(typ="safe")
    ci = yaml.load((root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    dependabot_path = root / ".github" / "dependabot.yml"
    dependabot = yaml.load(dependabot_path.read_text(encoding="utf-8")) if dependabot_path.exists() else {}
    return ci["jobs"], dependabot or {}


def _check_findings(root: Path) -> list[str]:
    res = runner.invoke(app, ["check", "--path", str(root), "--format", "json"])
    return [f["issue"] for f in json.loads(res.stdout)["findings"]]


def _runs(job: dict[str, Any]) -> list[str]:
    return [s["run"] for s in job["steps"] if "run" in s]


def _only_job(jobs: dict[str, Any]) -> dict[str, Any]:
    assert len(jobs) == 1, list(jobs)
    return next(iter(jobs.values()))


def _workdir(job: dict[str, Any]) -> str:
    return job.get("defaults", {}).get("run", {}).get("working-directory", ".")


def _setup_value(job: dict[str, Any], key: str) -> str | None:
    for step in job["steps"]:
        if key in step.get("with", {}):
            return str(step["with"][key])
    return None


def _updates(dependabot: dict[str, Any]) -> list[tuple[str, str]]:
    return [(u["package-ecosystem"], u["directory"]) for u in dependabot.get("updates", [])]


# --- A7: Node version from engines ranges ------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        (">=16.9.0", "24.x"),  # Hono's packages: the default line satisfies the range
        (">= 0.10.0", "24.x"),  # Express
        ("^20.19.0 || >=22.12.0", "24.x"),
        ("^16.9.0", "16.x"),  # the range rules out the default
        (">=18 <21", "20.x"),  # the newest LTS line inside the range
        ("<=20", "20.x"),
        ("18", "18.x"),  # exact pins stay exact
        ("v18.12", "18.x"),
        ("18.x", "18.x"),
        (">=27", "27.x"),  # no known LTS line fits: the minimum
        ("lts", None),
    ],
)
def test_node_version_for_engines(spec: str, expected: str | None):
    assert _node_version_for_engines(spec) == expected


def test_engines_range_sets_up_current_lts_and_check_agrees(tmp_path: Path):
    _write(
        tmp_path,
        {
            "package.json": _pkg("express", {"test": "mocha"}, engines={"node": ">= 18"}),
            "package-lock.json": "{}",
        },
    )
    jobs, _ = _generate(tmp_path)
    assert _setup_value(jobs["test"], "node-version") == "24.x"
    assert _check_findings(tmp_path) == []


def test_exact_engines_pin_is_kept(tmp_path: Path):
    _write(
        tmp_path,
        {"package.json": _pkg("app", {"test": "vitest"}, engines={"node": "18"}), "package-lock.json": "{}"},
    )
    jobs, _ = _generate(tmp_path)
    assert _setup_value(jobs["test"], "node-version") == "18.x"


def test_workspace_members_use_root_version_file_over_their_engines(tmp_path: Path):
    _write(
        tmp_path,
        {
            ".tool-versions": "nodejs 24.21.0\npnpm 12.6.0\n",
            "package.json": _pkg("hono", {"test": "vitest"}),
            "pnpm-lock.yaml": "",
            "pnpm-workspace.yaml": "packages:\n  - '.'\n  - 'adapters/*'\n",
            "adapters/bun/package.json": _pkg("@hono/bun", {"test": "vitest"}, engines={"node": ">=16.9.0"}),
        },
    )
    jobs, _ = _generate(tmp_path)
    adapter = next(j for j in jobs.values() if _workdir(j) == "adapters/bun")
    assert _setup_value(adapter, "node-version") == "24.21.0"


# --- D3: one job for a Cargo workspace ---------------------------------------------------------


def _crate(name: str) -> str:
    return f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n'


CARGO_VIRTUAL = {
    "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\nresolver = "2"\n',
    "Cargo.lock": "",
    "crates/cli/Cargo.toml": _crate("cli"),
    "crates/cli/src/lib.rs": "",
    "crates/core/Cargo.toml": _crate("core"),
    "crates/core/src/lib.rs": "",
    "crates/regex/Cargo.toml": _crate("regex"),
    "crates/regex/src/lib.rs": "",
}


@pytest.mark.parametrize(
    "root_manifest",
    [
        CARGO_VIRTUAL["Cargo.toml"],
        _crate("ripgrep") + '\n[workspace]\nmembers = ["crates/*"]\n',
    ],
    ids=["virtual", "root-package"],
)
def test_cargo_workspace_gets_one_job(tmp_path: Path, root_manifest: str):
    _write(tmp_path, {**CARGO_VIRTUAL, "Cargo.toml": root_manifest, "src/main.rs": "fn main() {}\n"})
    jobs, dependabot = _generate(tmp_path)
    runs = _runs(_only_job(jobs))
    assert "cargo test --workspace --verbose" in runs
    assert "cargo clippy --workspace --all-targets -- -D warnings" in runs
    assert not any("--release" in r for r in runs)
    assert _workdir(_only_job(jobs)) == "."
    assert [u for u in _updates(dependabot) if u[0] == "cargo"] == [("cargo", "/")]
    assert _check_findings(tmp_path) == []


@pytest.mark.parametrize("root_toolchain", [None, "1.85.0"], ids=["default", "root-pinned"])
def test_member_rust_toolchain_file_does_not_apply_to_the_root_job(tmp_path: Path, root_toolchain: str | None):
    # E4 (Axum): axum-macros has its own rust-toolchain (nightly for its UI tests). The root job runs
    # `cargo --workspace` from the root, where rustup uses the root's toolchain, so generate sets up
    # that one and check mustn't ask for the member's.
    files = {**CARGO_VIRTUAL, "crates/regex/rust-toolchain": "nightly-2026-05-04\n"}
    if root_toolchain:
        files["rust-toolchain"] = f"{root_toolchain}\n"
    _write(tmp_path / "axum", files)
    jobs, _ = _generate(tmp_path / "axum")
    assert _setup_value(_only_job(jobs), "toolchain") == (root_toolchain or "stable")
    assert _check_findings(tmp_path / "axum") == []


def test_check_still_reports_crates_a_root_job_does_not_test(tmp_path: Path):
    workflow = """\
name: ci
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: dtolnay/rust-toolchain@stable
      - run: cargo test
"""
    root_manifest = _crate("ripgrep") + '\n[workspace]\nmembers = ["crates/*"]\n'
    _write(
        tmp_path,
        {
            **CARGO_VIRTUAL,
            "Cargo.toml": root_manifest,
            "src/main.rs": "fn main() {}\n",
            ".heurix.toml": "[ci]\ninclude_dependabot = false\n",
            ".github/workflows/ci.yml": workflow,
        },
    )
    dirs = [i for i in _check_findings(tmp_path) if "Working directory" in i]
    assert len(dirs) == 3


# The workflow Heurix 0.6.0 generated for a two-crate workspace.
OLD_CARGO_WORKFLOW = """\
# Synthesized deterministically by Heurix (hx)
# Non-destructive updates: preserve blocks marked with # @heurix:preserve
name: CI
permissions:
  contents: read
concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
on:
  push:
    branches:
      - main
      - master
    paths:
      - '*'
      - .github/workflows/**
      - crates/a/**
      - crates/b/**
  pull_request:
    branches:
      - main
      - master
    paths:
      - '*'
      - .github/workflows/**
      - crates/a/**
      - crates/b/**
jobs:
  test-crates-a:
    runs-on: ubuntu-latest
    timeout-minutes: 60
    defaults:
      run:
        working-directory: crates/a
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
        with:
          persist-credentials: false
      - name: Set up Rust (stable)
        uses: dtolnay/rust-toolchain@stable
        with:
          toolchain: stable
      - name: Rust Cache
        uses: Swatinem/rust-cache@v2
        with:
          workspaces: . -> target
          prefix-key: test-crates-a
      - name: Lint code (rust)
        run: cargo clippy -- -D warnings
      - name: Build (rust)
        run: cargo build --release
      - name: Run tests (rust)
        run: cargo test --verbose
  test-crates-b:
    runs-on: ubuntu-latest
    timeout-minutes: 60
    defaults:
      run:
        working-directory: crates/b
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
        with:
          persist-credentials: false
      - name: Set up Rust (stable)
        uses: dtolnay/rust-toolchain@stable
        with:
          toolchain: stable
      - name: Rust Cache
        uses: Swatinem/rust-cache@v2
        with:
          workspaces: . -> target
          prefix-key: test-crates-b
      - name: Lint code (rust)
        run: cargo clippy -- -D warnings
      - name: Build (rust)
        run: cargo build --release
      - name: Run tests (rust)
        run: cargo test --verbose
"""


def test_regenerating_replaces_per_crate_jobs(tmp_path: Path):
    files = {k: v for k, v in CARGO_VIRTUAL.items() if not k.startswith("crates/regex")}
    _write(tmp_path, {**files, ".github/workflows/ci.yml": OLD_CARGO_WORKFLOW})
    res = runner.invoke(app, ["generate", "--path", str(tmp_path), "--yes", "--no-explain", "--no-k8s"])
    assert res.exit_code == 0, res.stdout
    out = " ".join(res.stdout.split())
    assert "jobs.test-crates-b: removed" in out
    assert "Build (rust)']: removed" in out
    jobs = YAML(typ="safe").load((tmp_path / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
    runs = _runs(_only_job(jobs))
    assert runs == ["cargo clippy --workspace --all-targets -- -D warnings", "cargo test --workspace --verbose"]
    assert _check_findings(tmp_path) == []


# --- D4: uv workspaces -------------------------------------------------------------------------

UV_WORKSPACE = {
    "pyproject.toml": ('[dependency-groups]\ndev = ["ruff"]\n\n[tool.uv.workspace]\nmembers = ["backend"]\n'),
    "uv.lock": "",
    "backend/pyproject.toml": (
        '[project]\nname = "app"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        'dependencies = ["fastapi"]\n\n[dependency-groups]\ndev = ["pytest"]\n'
    ),
    "backend/app/__init__.py": "",
    "backend/app/main.py": "x = 1\n",
    "backend/tests/__init__.py": "",
    "backend/tests/test_main.py": "def test_x():\n    assert True\n",
}


def test_virtual_uv_workspace_root_gets_no_job(tmp_path: Path):
    _write(tmp_path, UV_WORKSPACE)
    jobs, dependabot = _generate(tmp_path)
    assert [_workdir(j) for j in jobs.values()] == ["backend"]
    backend = next(iter(jobs.values()))
    assert any(r.startswith("uv sync --frozen") for r in _runs(backend))
    assert [u for u in _updates(dependabot) if u[0] == "pip"] == [("pip", "/")]
    assert _check_findings(tmp_path) == []


def test_uv_workspace_root_with_tests_keeps_its_job(tmp_path: Path):
    _write(tmp_path, {**UV_WORKSPACE, "tests/test_tools.py": "def test_tools():\n    assert True\n"})
    jobs, _ = _generate(tmp_path)
    assert sorted(_workdir(j) for j in jobs.values()) == [".", "backend"]


def test_uv_workspace_root_that_is_a_project_keeps_its_job(tmp_path: Path):
    root = '[project]\nname = "tools"\nversion = "0.1.0"\n\n[tool.uv.workspace]\nmembers = ["backend"]\n'
    _write(tmp_path, {**UV_WORKSPACE, "pyproject.toml": root})
    jobs, _ = _generate(tmp_path)
    assert "." in [_workdir(j) for j in jobs.values()]


# --- D1: large Node workspaces -----------------------------------------------------------------


def _pnpm_workspace(count: int, *, root_scripts: dict[str, str] | None = None) -> dict[str, str]:
    files = {
        "package.json": _pkg("monorepo", root_scripts or {}, private=True),
        "pnpm-lock.yaml": "",
        "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n",
    }
    for i in range(count):
        files[f"packages/pkg{i:02d}/package.json"] = _pkg(f"pkg{i}", {"test": "vitest run", "build": "tsc"})
    return files


def test_fixture_and_install_only_packages_get_no_job(tmp_path: Path):
    files = {
        "package.json": _pkg("monorepo", private=True),
        "pnpm-lock.yaml": "",
        "pnpm-workspace.yaml": (
            "packages:\n  - 'packages/*'\n  - 'playground/**'\n  - 'packages/**/__tests__/**'\n  - docs\n"
        ),
        "packages/vite/package.json": _pkg("vite", {"build": "rollup -c", "lint": "eslint ."}),
        "packages/vite/src/__tests__/fixtures/cjs/package.json": _pkg("cjs-fixture", {"build": "x"}, private=True),
        "packages/vite/src/__tests__/fixtures/dep/node_modules/dep/package.json": _pkg("dep"),
        "playground/alias/package.json": _pkg("playground-alias", {"build": "vite build"}, private=True),
        "docs/package.json": _pkg("docs", {"docs-dev": "vitepress dev"}, private=True),
    }
    _write(tmp_path, files)
    jobs, dependabot = _generate(tmp_path)
    assert [_workdir(j) for j in jobs.values()] == ["packages/vite"]
    assert _updates(dependabot) == [("github-actions", "/"), ("npm", "/")]


def test_large_pnpm_workspace_gets_one_root_job(tmp_path: Path):
    count = WORKSPACE_JOB_THRESHOLD + 1
    _write(tmp_path, _pnpm_workspace(count, root_scripts={"lint": "eslint ."}))
    jobs, dependabot = _generate(tmp_path)
    runs = _runs(_only_job(jobs))
    assert "pnpm -r --if-present run test" in runs
    assert "pnpm -r --if-present run build" in runs
    # The root's own lint script lints the whole repository.
    assert "pnpm run lint" in runs
    assert _updates(dependabot) == [("github-actions", "/"), ("npm", "/")]
    assert _check_findings(tmp_path) == []


def test_large_workspace_includes_root_script_alongside_members(tmp_path: Path):
    count = WORKSPACE_JOB_THRESHOLD + 1
    _write(tmp_path, _pnpm_workspace(count, root_scripts={"test": "vitest run scripts"}))
    jobs, _ = _generate(tmp_path)
    assert "pnpm -r --if-present --include-workspace-root run test" in _runs(_only_job(jobs))


def test_large_workspace_does_not_rerun_an_orchestrating_root_script(tmp_path: Path):
    count = WORKSPACE_JOB_THRESHOLD + 1
    _write(tmp_path, _pnpm_workspace(count, root_scripts={"build": "pnpm -r build"}))
    jobs, _ = _generate(tmp_path)
    runs = _runs(_only_job(jobs))
    assert "pnpm -r --if-present run build" in runs
    assert not any("include-workspace-root" in r for r in runs)


def test_small_workspace_keeps_a_job_per_package(tmp_path: Path):
    _write(tmp_path, _pnpm_workspace(3))
    jobs, dependabot = _generate(tmp_path)
    assert sorted(_workdir(j) for j in jobs.values()) == ["packages/pkg00", "packages/pkg01", "packages/pkg02"]
    # One Dependabot entry for the shared lockfile, not one per package.
    assert _updates(dependabot) == [("github-actions", "/"), ("npm", "/")]


def test_large_npm_workspace_uses_workspaces_flag(tmp_path: Path):
    files = {
        "package.json": _pkg("monorepo", private=True, workspaces=["packages/*"]),
        "package-lock.json": "{}",
    }
    for i in range(WORKSPACE_JOB_THRESHOLD + 1):
        files[f"packages/pkg{i:02d}/package.json"] = _pkg(f"pkg{i}", {"test": "jest"})
    _write(tmp_path, files)
    jobs, _ = _generate(tmp_path)
    assert "npm run test --workspaces --if-present" in _runs(_only_job(jobs))
    assert _check_findings(tmp_path) == []


def _yarn_workspace(root_scripts: dict[str, str]) -> dict[str, str]:
    files = {
        "package.json": _pkg("monorepo", root_scripts, private=True, workspaces=["packages/*"]),
        "yarn.lock": "",
    }
    for i in range(WORKSPACE_JOB_THRESHOLD + 1):
        files[f"packages/pkg{i:02d}/package.json"] = _pkg(f"pkg{i}", {"test": "jest"})
    return files


def test_large_yarn_workspace_runs_orchestrating_root_script(tmp_path: Path):
    _write(tmp_path, _yarn_workspace({"test": "turbo run test"}))
    jobs, _ = _generate(tmp_path)
    assert "yarn test" in _runs(_only_job(jobs))
    assert _check_findings(tmp_path) == []


def test_large_yarn_workspace_without_orchestration_keeps_package_jobs(tmp_path: Path):
    _write(tmp_path, _yarn_workspace({}))
    jobs, _ = _generate(tmp_path)
    assert len(jobs) == WORKSPACE_JOB_THRESHOLD + 1


# --- D2: a workspace root that is also a package ----------------------------------------------


def test_root_package_with_own_scripts_gets_a_job(tmp_path: Path):
    _write(
        tmp_path,
        {
            "package.json": _pkg("hono", {"test": "vitest --run", "lint": "eslint src", "build": "pnpm -r build"}),
            "pnpm-lock.yaml": "",
            "pnpm-workspace.yaml": "packages:\n  - '.'\n  - 'adapters/*'\n",
            "src/index.ts": "export {}\n",
            "adapters/bun/package.json": _pkg("@hono/bun", {"test": "vitest", "build": "tsc"}),
            "adapters/deno/package.json": _pkg("@hono/deno", {"test": "vitest", "build": "tsc"}),
        },
    )
    jobs, _ = _generate(tmp_path)
    by_dir = {_workdir(j): j for j in jobs.values()}
    assert sorted(by_dir) == [".", "adapters/bun", "adapters/deno"]
    root_runs = _runs(by_dir["."])
    assert "pnpm test" in root_runs and "pnpm run lint" in root_runs
    # `pnpm -r build` builds the adapters, which have jobs of their own.
    assert "pnpm run build" not in root_runs
    assert _check_findings(tmp_path) == []


def test_root_with_only_orchestrating_scripts_gets_no_job(tmp_path: Path):
    _write(
        tmp_path,
        {
            "package.json": _pkg("t3", {"build": "turbo build", "lint": "turbo lint && manypkg check"}),
            "pnpm-lock.yaml": "",
            "pnpm-workspace.yaml": "packages:\n  - 'cli'\n  - 'www'\n",
            "cli/package.json": _pkg("create-t3-app", {"build": "tsup", "lint": "eslint ."}),
            "www/package.json": _pkg("www", {"build": "astro build"}),
        },
    )
    jobs, _ = _generate(tmp_path)
    assert sorted(_workdir(j) for j in jobs.values()) == ["cli", "www"]


def test_root_scripts_that_filter_packages_by_name_get_no_job(tmp_path: Path):
    root_scripts = {"lint": "bun run --filter frontend lint", "test": "bun run --filter frontend test"}
    _write(
        tmp_path,
        {
            "package.json": _pkg("template", root_scripts, private=True, workspaces=["frontend", "packages/*"]),
            "bun.lock": "",
            "frontend/package.json": _pkg("frontend", {"lint": "biome check", "test": "vitest", "build": "vite build"}),
            "packages/emails/package.json": _pkg("emails", {"build": "email export"}),
        },
    )
    jobs, _ = _generate(tmp_path)
    assert sorted(_workdir(j) for j in jobs.values()) == ["frontend", "packages/emails"]
    assert _check_findings(tmp_path) == []


@pytest.mark.parametrize(
    ("command", "delegates"),
    [
        ("pnpm --filter web test", True),
        ("pnpm --filter ./apps/web test", True),
        ("npm test -w web", True),
        ("yarn workspace web test", True),
        ("bun run --filter '*' test", True),
        ("turbo run test", True),
        ("pnpm -r test", True),
        ("vitest run", False),
        ("eslint .", False),
    ],
)
def test_delegates_to_members(tmp_path: Path, command: str, delegates: bool):
    assert WorkspaceCoverage.delegates_to_members(tmp_path, command) is delegates


def test_root_script_followed_to_delegating_script(tmp_path: Path):
    _write(tmp_path, {"package.json": _pkg("root", {"test": "pnpm test:all", "test:all": "pnpm -r test"})})
    assert WorkspaceCoverage.delegates_to_members(tmp_path, "pnpm test") is True
