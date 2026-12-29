"""Projects that pin Yarn 2+ need Corepack: the runner's Yarn 1 refuses to run in them (prettier/prettier)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from cli_runner import CliRunner
from heurix.cli import app

COREPACK = {"name": "Enable Corepack", "run": "corepack enable"}


def _hx(root: Path, *args: str) -> str:
    result = CliRunner().invoke(app, [args[0], "--path", str(root), *args[1:]])
    assert result.exit_code == 0, result.output
    return result.output


def _repo(root: Path, spec: str | None, package: str = ".") -> Path:
    folder = root / package
    folder.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {"name": "app", "scripts": {"test": "jest"}}
    if spec:
        data["packageManager"] = spec
    (folder / "package.json").write_text(json.dumps(data), encoding="utf-8")
    (folder / "yarn.lock").write_text("", encoding="utf-8")
    return root


def _steps(root: Path) -> list[dict[str, Any]]:
    doc = YAML(typ="safe").load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    return next(iter(doc["jobs"].values()))["steps"]


@pytest.mark.parametrize("spec", ["yarn@4.19.0", "yarn@2.4.3", "yarn@10.0.0+sha224.abc"])
def test_modern_yarn_enables_corepack_before_setup_node(tmp_path: Path, spec: str) -> None:
    _hx(_repo(tmp_path, spec), "generate", "--yes")
    steps = _steps(tmp_path)
    position = steps.index(COREPACK)
    assert steps[position + 1]["uses"].startswith("actions/setup-node@")
    _hx(tmp_path, "check")


@pytest.mark.parametrize("spec", [None, "yarn@1.22.22", "pnpm@9.0.0"])
def test_other_projects_do_not(tmp_path: Path, spec: str | None) -> None:
    _hx(_repo(tmp_path, spec), "generate", "--yes")
    assert COREPACK not in _steps(tmp_path)


def test_regenerating_adds_the_step_in_place(tmp_path: Path) -> None:
    _hx(_repo(tmp_path, None), "generate", "--yes")
    before = _steps(tmp_path)
    _repo(tmp_path, "yarn@4.19.0")
    # A workflow from an earlier version may enable Corepack its own way, so this is not drift.
    _hx(tmp_path, "check")
    _hx(tmp_path, "generate", "--yes")
    after = _steps(tmp_path)
    assert [step for step in after if step != COREPACK] == before
    assert after.index(COREPACK) == 1
    workflow = tmp_path / ".github/workflows/ci.yml"
    text = workflow.read_text(encoding="utf-8")
    _hx(tmp_path, "generate", "--yes")
    assert workflow.read_text(encoding="utf-8") == text


def test_package_in_a_subfolder(tmp_path: Path) -> None:
    _hx(_repo(tmp_path, "yarn@4.19.0", "web"), "generate", "--yes")
    assert COREPACK in _steps(tmp_path)
