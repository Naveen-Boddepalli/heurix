"""
`hx check` findings on healthy repositories (C1-C4 in the 0.6.0 real-repo run).

The Marketplace Action fails a pull request whenever `hx check` reports drift, so a false
positive blocks a repository that is fine. These came from Express (an `engines` range read as
one version), Hono, ripgrep and Vite (per-package jobs demanded from repositories that test from
the root), Flask, DRF and Vite (a fixed workflow name and Dependabot), and Deno's own repo and a
docs-only list (`check` demanding files `generate` refuses to write).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from cli_runner import CliRunner
from heurix.cli import app
from heurix.core.versions import parse_version, satisfies_range, versions_match

runner = CliRunner()


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _check(root: Path) -> tuple[int, list[dict[str, Any]], str]:
    res = runner.invoke(app, ["check", "--path", str(root), "--format", "json"])
    report = json.loads(res.stdout)
    # In JSON mode, notices go to stderr so stdout stays a valid report.
    return res.exit_code, report["findings"], res.stderr


def _issues(findings: list[dict[str, Any]]) -> list[str]:
    return [f["issue"] for f in findings]


def _generate(root: Path) -> None:
    res = runner.invoke(app, ["generate", "--path", str(root), "--yes", "--no-explain", "--no-k8s"])
    assert res.exit_code == 0, res.stdout


# --- version helpers -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("found", "spec", "expected"),
    [
        ("18", ">= 18", True),
        (26, ">= 18", True),
        ("16", ">=18", False),
        ("24.x", ">=16.9.0", True),
        ("18", "^16.9.0", False),
        ("16", "^16.9.0", True),
        ("20", "^20.19.0 || >=22.12.0", True),
        ("21", "^20.19.0 || >=22.12.0", False),
        ("19", "18 || 20", False),
        ("18", "16 - 20", True),
        ("22", "16 - 20", False),
        ("19", ">18", True),
        ("18.x", ">18", False),
        ("3.12", ">=3.10,<4", True),
        ("3.9", ">=3.10", False),
        ("3.13", "~=3.11", True),
        ("3.12", ">=3.10, !=3.11.*", True),
        ("lts/*", ">=18", None),
        ("18", "a weird range", None),
    ],
)
def test_satisfies_range(found: object, spec: str, expected: bool | None):
    assert satisfies_range(found, spec) is expected


@pytest.mark.parametrize(
    ("expected", "found", "match"),
    [
        ("18.x", "18", True),
        ("18.x", 18, True),
        ("18.x", "v18.20.1", True),
        ("3.12", "3.12.4", True),
        ("3.12", "3.13", False),
        ("22.11.0", "22", False),
        ("22.11.0", "22.11.0", True),
        ("stable", "stable", True),
    ],
)
def test_versions_match(expected: str, found: object, match: bool):
    assert versions_match(expected, found) is match


def test_parse_version_wildcards():
    assert parse_version("18.x") == (18, None, None)
    assert parse_version("v3.12.4") == (3, 12, 4)
    assert parse_version("lts/*") is None


# --- C1: version ranges, integer matrices, version files ---------------------------------------

EXPRESS_WORKFLOW = """\
name: ci
on: [push]
jobs:
  test:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [ubuntu-latest, windows-latest]
        node-version: [18, 19, 20, 21, 22, 23, 24, 25, 26]
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: ${{ matrix.node-version }}
      - run: npm install
      - run: npm test
"""


def _express(root: Path, engines: str, workflow: str = EXPRESS_WORKFLOW) -> Path:
    return _write(
        root,
        {
            "package.json": json.dumps({"name": "express", "engines": {"node": engines}, "scripts": {"test": "mocha"}}),
            ".github/workflows/ci.yml": workflow,
            ".heurix.toml": "[ci]\ninclude_dependabot = false\n",
        },
    )


def test_engines_range_is_satisfied_by_an_integer_matrix(tmp_path: Path):
    # Express: `>= 18` was read as "18.x", and the YAML integers in the matrix never matched it.
    code, findings, _ = _check(_express(tmp_path, ">= 18"))
    assert not [i for i in _issues(findings) if "Runtime version" in i], findings
    assert code == 0, findings


def test_engines_range_outside_the_workflow_is_still_reported(tmp_path: Path):
    _, findings, _ = _check(_express(tmp_path, ">= 28"))
    mismatches = [i for i in _issues(findings) if "Runtime version mismatch" in i]
    assert len(mismatches) == 1
    assert "requires node >= 28 (package.json (engines))" in mismatches[0]


def test_lts_alias_alone_is_not_judged(tmp_path: Path):
    workflow = EXPRESS_WORKFLOW.replace("node-version: ${{ matrix.node-version }}", "node-version: lts/*")
    _, findings, _ = _check(_express(tmp_path, ">= 18", workflow))
    assert not [i for i in _issues(findings) if "Runtime version" in i], findings


def test_exact_pin_still_compares_by_meaning(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            ".nvmrc": "20\n",
            "package.json": json.dumps({"name": "app", "scripts": {"test": "vitest run"}}),
            ".heurix.toml": "[ci]\ninclude_dependabot = false\n",
            ".github/workflows/ci.yml": EXPRESS_WORKFLOW.replace("[18, 19, 20, 21, 22, 23, 24, 25, 26]", "['22']"),
        },
    )
    _, findings, _ = _check(root)
    assert any("node 20.x (.nvmrc), not found" in i for i in _issues(findings)), findings


@pytest.mark.parametrize(
    "setup",
    [
        "node-version-file: '.tool-versions'",
        "node-version: ${{ steps.versions.outputs.node }}",
    ],
)
def test_versions_read_at_run_time_are_accepted(tmp_path: Path, setup: str):
    # Hono's jobs read Node from .tool-versions; Axum reads its nightly toolchain into a step output.
    workflow = EXPRESS_WORKFLOW.replace("node-version: ${{ matrix.node-version }}", setup)
    _, findings, _ = _check(_express(tmp_path, ">=16.9.0", workflow))
    assert not [i for i in _issues(findings) if "Runtime version" in i or "Unpinned" in i], findings


def test_pnpm_setup_runtime_counts_as_the_node_version(tmp_path: Path):
    # Vite installs Node with pnpm/setup's `runtime: node@<version>`.
    workflow = """\
name: CI
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        node_version: [20, 22, 24]
    steps:
      - uses: actions/checkout@v4
      - uses: pnpm/setup@v3
        with:
          runtime: node@${{ matrix.node_version }}
      - run: pnpm install
      - run: pnpm test
"""
    root = _write(
        tmp_path,
        {
            "package.json": json.dumps(
                {"name": "vite-monorepo", "engines": {"node": "^20.19.0 || >=22.12.0"}, "scripts": {"test": "vitest"}}
            ),
            "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
            ".heurix.toml": "[ci]\ninclude_dependabot = false\n",
            ".github/workflows/ci.yml": workflow,
        },
    )
    code, findings, _ = _check(root)
    assert code == 0, findings


# --- C2: workspace-wide commands cover their members ---------------------------------------------

CARGO_WORKSPACE = {
    "Cargo.toml": (
        '[package]\nname = "ripgrep"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[workspace]\nmembers = ["crates/cli", "crates/core"]\n'
    ),
    "src/main.rs": "fn main() {}\n",
    "crates/cli/Cargo.toml": '[package]\nname = "grep-cli"\nversion = "0.1.0"\nedition = "2021"\n',
    "crates/cli/src/lib.rs": "",
    "crates/core/Cargo.toml": '[package]\nname = "grep-core"\nversion = "0.1.0"\nedition = "2021"\n',
    "crates/core/src/lib.rs": "",
    ".heurix.toml": "[ci]\ninclude_dependabot = false\n",
}


@pytest.mark.parametrize(
    "command",
    [
        "cargo test --workspace",
        "${{ env.CARGO }} test --verbose --workspace ${{ env.TARGET_FLAGS }}",
        "cargo clippy --all --all-targets",
    ],
)
def test_cargo_workspace_commands_cover_members(tmp_path: Path, command: str):
    workflow = f"""\
name: ci
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: dtolnay/rust-toolchain@stable
      - run: {command}
"""
    root = _write(tmp_path, {**CARGO_WORKSPACE, ".github/workflows/ci.yml": workflow})
    _, findings, _ = _check(root)
    assert not [i for i in _issues(findings) if "Working directory" in i], findings


def test_members_without_workspace_command_are_still_reported(tmp_path: Path):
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
    root = _write(tmp_path, {**CARGO_WORKSPACE, ".github/workflows/ci.yml": workflow})
    _, findings, _ = _check(root)
    dirs = sorted(i for i in _issues(findings) if "Working directory" in i)
    assert len(dirs) == 2
    assert "'crates/cli'" in dirs[0]


PNPM_WORKSPACE = {
    "package.json": json.dumps(
        {
            "name": "hono",
            "scripts": {
                "test": "vitest --run",
                "build": "tsc",
                "test:adapters": 'pnpm -r --filter "./adapters/*" run test',
            },
        }
    ),
    "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
    "pnpm-workspace.yaml": "packages:\n  - '.'\n  - 'adapters/*'\n",
    "adapters/aws-lambda/package.json": json.dumps(
        {"name": "@hono/aws-lambda", "scripts": {"test": "vitest --run", "build": "tsc"}}
    ),
    "adapters/node/package.json": json.dumps({"name": "@hono/node", "scripts": {"test": "vitest --run"}}),
    ".heurix.toml": "[ci]\ninclude_dependabot = false\n",
}


def _pnpm_workflow(*commands: str) -> str:
    runs = "\n".join(f"      - run: {c}" for c in commands)
    return f"""\
name: ci
on: [push]
jobs:
  main:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: pnpm/action-setup@v4
      - uses: actions/setup-node@v4
        with:
          node-version: 24
      - run: pnpm install
{runs}
"""


@pytest.mark.parametrize(
    "commands",
    [
        ("pnpm -r run test",),
        ("pnpm --recursive test",),
        ('pnpm --filter "./adapters/*" run test',),
        ("pnpm turbo run test",),
        ("npx nx run-many -t test",),
        ("npm test --workspaces",),
    ],
)
def test_workspace_commands_cover_node_members(tmp_path: Path, commands: tuple[str, ...]):
    root = _write(tmp_path, {**PNPM_WORKSPACE, ".github/workflows/ci.yml": _pnpm_workflow("pnpm test", *commands)})
    _, findings, _ = _check(root)
    assert not [i for i in _issues(findings) if "Working directory" in i], findings


def test_root_scripts_are_followed_into_another_workflow(tmp_path: Path):
    # Hono tests its adapters in ci-adapters.yml through `pnpm run test:adapters`.
    root = _write(
        tmp_path,
        {
            **PNPM_WORKSPACE,
            ".github/workflows/ci.yml": _pnpm_workflow("pnpm test"),
            ".github/workflows/ci-adapters.yml": _pnpm_workflow("pnpm run build", "pnpm run test:adapters"),
        },
    )
    _, findings, _ = _check(root)
    assert not [i for i in _issues(findings) if "Working directory" in i], findings


def test_a_filter_covers_only_its_paths(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            **PNPM_WORKSPACE,
            "pnpm-workspace.yaml": "packages:\n  - '.'\n  - 'adapters/*'\n  - 'tools/*'\n",
            "tools/bench/package.json": json.dumps({"name": "bench", "scripts": {"test": "node --test"}}),
            ".github/workflows/ci.yml": _pnpm_workflow("pnpm test", "pnpm run test:adapters"),
        },
    )
    _, findings, _ = _check(root)
    dirs = [i for i in _issues(findings) if "Working directory" in i]
    assert len(dirs) == 1 and "'tools/bench'" in dirs[0], findings


# --- C3: workflow file name and Renovate ---------------------------------------------------------

FLASK = {
    "pyproject.toml": '[project]\nname = "flask"\nrequires-python = ">=3.10"\ndependencies = ["pytest"]\n',
    "tests/test_app.py": "def test_ok():\n    assert True\n",
}


def test_workflow_policy_names_the_ci_file(tmp_path: Path):
    root = _write(tmp_path, {**FLASK, ".heurix.toml": '[ci]\nworkflow = "tests.yaml"\ninclude_dependabot = false\n'})
    _generate(root)
    workflows = sorted(p.name for p in (root / ".github/workflows").iterdir())
    assert workflows == ["tests.yaml"]
    code, findings, _ = _check(root)
    assert code == 0, findings


def test_workflow_policy_merges_into_the_existing_file(tmp_path: Path):
    existing = """\
name: Tests
on: [push]
jobs:
  tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: echo hand-written
"""
    root = _write(
        tmp_path,
        {
            **FLASK,
            ".github/workflows/tests.yaml": existing,
            ".heurix.toml": '[ci]\nworkflow = ".github/workflows/tests.yaml"\ninclude_dependabot = false\n',
        },
    )
    _generate(root)
    assert sorted(p.name for p in (root / ".github/workflows").iterdir()) == ["tests.yaml"]
    merged = (root / ".github/workflows/tests.yaml").read_text(encoding="utf-8")
    assert "echo hand-written" in merged
    assert "Run tests (python)" in merged


def test_without_workflow_policy_check_still_wants_ci_yml(tmp_path: Path):
    root = _write(
        tmp_path,
        {**FLASK, ".github/workflows/tests.yaml": "name: t\non: [push]\njobs: {}\n", ".heurix.toml": "[ci]\n"},
    )
    _, findings, _ = _check(root)
    assert any(f["file"] == ".github/workflows/ci.yml" for f in findings)


@pytest.mark.parametrize("bad", ["../ci.yml", "sub/ci.yml", "ci.json", ".hidden.yml", 3])
def test_invalid_workflow_names_are_rejected(tmp_path: Path, bad: object):
    value = f'"{bad}"' if isinstance(bad, str) else str(bad)
    root = _write(tmp_path, {**FLASK, ".heurix.toml": f"[ci]\nworkflow = {value}\n"})
    _generate(root)
    # The invalid key is dropped with a warning, so the default name is used.
    assert (root / ".github/workflows/ci.yml").is_file()


@pytest.mark.parametrize(
    "files",
    [
        {"renovate.json": "{}"},
        {".github/renovate.json5": "{}"},
        {".renovaterc": "{}"},
        {"package.json": json.dumps({"name": "x", "renovate": {"extends": ["config:base"]}})},
    ],
)
def test_renovate_replaces_dependabot(tmp_path: Path, files: dict[str, str]):
    root = _write(tmp_path, {**FLASK, **files})
    _generate(root)
    assert not (root / ".github/dependabot.yml").exists()
    _, findings, _ = _check(root)
    assert not [f for f in findings if "dependabot" in f["file"]], findings


# --- C4: nothing detected ------------------------------------------------------------------------


def test_unsupported_ecosystem_is_named_and_check_passes(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "deno.json": "{}",
            "main.ts": "console.log('hi')\n",
            ".github/workflows/ci.yml": "name: ci\non: [push]\njobs: {}\n",
        },
    )
    code, findings, notice = _check(root)
    assert code == 0 and findings == []
    assert "deno.json (Deno)" in notice
    res = runner.invoke(app, ["generate", "--path", str(root), "--yes", "--no-explain"])
    assert "deno.json (Deno)" in res.stdout
    assert "Heurix doesn't support that yet" in res.stdout


def test_docs_only_repository_has_nothing_to_check(tmp_path: Path):
    root = _write(tmp_path, {"README.md": "# Awesome list\n", "contributing.md": "Be nice.\n"})
    code, findings, _ = _check(root)
    assert code == 0 and findings == []
    res = runner.invoke(app, ["check", "--path", str(root)])
    assert res.exit_code == 0
    assert "Zero Drift" not in res.stdout
    assert "Skipping drift checks" in res.stdout


def test_security_audit_still_runs_with_nothing_detected(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "README.md": "# docs\n",
            ".github/workflows/ci.yml": (
                "name: ci\non: [pull_request_target]\njobs:\n  x:\n    runs-on: ubuntu-latest\n"
                "    steps:\n      - uses: actions/checkout@main\n"
            ),
        },
    )
    res = runner.invoke(app, ["check", "--path", str(root), "--security"])
    assert res.exit_code == 1, res.stdout


@pytest.mark.parametrize("source", ["engines", ".nvmrc", "both"])
def test_bun_only_workflow_with_node_metadata(tmp_path: Path, source: str):
    package: dict[str, Any] = {"name": "web", "packageManager": "bun@1.2.0", "scripts": {"test": "bun test"}}
    if source != ".nvmrc":
        package["engines"] = {"node": ">=20"}
    if source != "engines":
        _write(tmp_path, {".nvmrc": "22\n"})
    _write(tmp_path, {"package.json": json.dumps(package), "bun.lock": "{}"})
    _generate(tmp_path)
    path = tmp_path / ".github/workflows/ci.yml"
    original = path.read_text()
    assert "oven-sh/setup-bun" in original and "actions/setup-node" not in original
    assert _check(tmp_path)[:2] == (0, [])

    path.unlink()
    assert _check(tmp_path)[0] == 1
    result = runner.invoke(app, ["fix", "--path", str(tmp_path)])
    assert result.exit_code == 0, result.stdout
    assert path.read_text() == original
    assert _check(tmp_path)[:2] == (0, [])

    # A hand-written Node step still needs a compatible pin, even if the job also uses Bun.
    for options in ("", '        with:\n          node-version: "16"\n'):
        node = "      - uses: actions/setup-node@v7\n" + options
        path.write_text(original.replace("    steps:\n", "    steps:\n" + node, 1))
        code, findings, _ = _check(tmp_path)
        assert code == 1 and any("version mismatch" in issue for issue in _issues(findings))
