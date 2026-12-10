"""
Generated CI that failed when it ran on GitHub Actions (2026-12-10): `go test -cover` breaking
tests that run built binaries (cli/cli), clippy made fatal in a project that never runs it
(ripgrep), workspace packages tested before the workspace packages they import were built (Hono),
Playwright run without browsers (FastAPI template), Kubernetes YAML the repository's formatter
rejects (bakerydemo) and `.env.example` placeholders copied into the build (Vercel Commerce).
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
