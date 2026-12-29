"""The CLI must not crash when stdout cannot represent its symbols."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def _hx(root: Path, *args: str, code: int = 0, **env: str) -> bytes:
    result = subprocess.run(
        [sys.executable, "-c", "from heurix.cli import app; app()", *args],
        cwd=root,
        capture_output=True,
        env={**os.environ, "PYTHONUTF8": "0", **env},
    )
    assert result.returncode == code, result.stdout + result.stderr
    assert b"UnicodeEncodeError" not in result.stderr
    return result.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "caf\u00e9-\u65e5\u672c"
    root.mkdir()
    (root / "package.json").write_text('{"name": "d", "scripts": {"test": "jest"}}', encoding="utf-8")
    return root


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
def test_commands_survive_limited_encodings(repo: Path, encoding: str) -> None:
    env = {"PYTHONIOENCODING": encoding}
    assert json.loads(_hx(repo, "scan", **env))["repo_name"] == repo.name
    assert b"Drift Detected" in _hx(repo, "check", code=1, **env)
    assert b"ci.yml" in _hx(repo, "check", "--format", "markdown", code=1, **env)
    assert b"name: CI" in _hx(repo, "diff", **env)
    assert b"Successfully synthesized" in _hx(repo, "generate", "--yes", **env)


def test_utf8_output_and_chosen_error_handlers_are_unchanged(repo: Path) -> None:
    assert "\u26a0".encode() in _hx(repo, "check", code=1, PYTHONIOENCODING="utf-8")
    assert repo.name.encode() in _hx(repo, "scan", PYTHONIOENCODING="utf-8")
    assert rb"\u26a0" in _hx(repo, "check", code=1, PYTHONIOENCODING="ascii:backslashreplace")
