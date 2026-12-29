"""A folder with Rust and Node code whose Node side the root workspace job covers (solidjs/solid)."""

from __future__ import annotations

import json
from pathlib import Path

from cli_runner import CliRunner
from heurix.cli import app


def _repo(root: Path) -> Path:
    scripts = {"build": "tsc", "test": "vitest run"}
    files = {
        "package.json": json.dumps(
            {"name": "root", "private": True, "packageManager": "pnpm@10.0.0", "scripts": {"test": "turbo run test"}}
        ),
        "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n",
        "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
        ".nvmrc": "24\n",
        # Enough packages for one recursive root job instead of a job for each.
        **{f"packages/p{i}/package.json": json.dumps({"name": f"p{i}", "scripts": scripts}) for i in range(24)},
        "packages/compiler/package.json": json.dumps({"name": "compiler", "scripts": scripts}),
        "packages/compiler/Cargo.toml": '[package]\nname = "compiler"\nversion = "0.1.0"\nedition = "2021"\n',
        "packages/compiler/src/lib.rs": "pub fn f() {}\n",
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _run(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, list(args))
    return result.exit_code, result.output


def test_rust_job_is_not_checked_for_node(tmp_path: Path) -> None:
    root = str(_repo(tmp_path))
    assert _run("generate", "--path", root, "--yes")[0] == 0
    ci = (tmp_path / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "cargo test" in ci and "pnpm -r" in ci
    code, output = _run("check", "--path", root)
    assert code == 0, output


def test_wrong_node_version_is_still_drift(tmp_path: Path) -> None:
    root = str(_repo(tmp_path))
    _run("generate", "--path", root, "--yes")
    ci = tmp_path / ".github/workflows/ci.yml"
    text = ci.read_text(encoding="utf-8")
    assert "24.x" in text
    ci.write_text(text.replace("24.x", "18.x"), encoding="utf-8")
    assert _run("check", "--path", root)[0] == 1
