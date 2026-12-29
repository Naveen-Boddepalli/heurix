"""Test scripts that only print a message and fail (gatsbyjs/gatsby-starter-blog)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from heurix.detectors import analyze_repository


def _test_cmd(root: Path, script: str) -> str | None:
    (root / "package.json").write_text(json.dumps({"name": "a", "scripts": {"test": script}}), encoding="utf-8")
    node = analyze_repository(root).get_language("node")
    assert node is not None
    return node.test_cmd


@pytest.mark.parametrize(
    "script",
    [
        'echo "Error: no test specified" && exit 1',
        'echo "Write tests! -> https://gatsby.dev/unit-testing" && exit 1',
        "echo 'TODO; later' ; exit 2",
        "echo nothing yet && exit 1",
        "exit 1",
    ],
)
def test_placeholder_is_not_run(tmp_path: Path, script: str) -> None:
    assert _test_cmd(tmp_path, script) is None


@pytest.mark.parametrize("script", ["jest", 'echo "running" && jest', "jest || exit 1", "echo skipped && exit 0"])
def test_other_scripts_still_run(tmp_path: Path, script: str) -> None:
    assert _test_cmd(tmp_path, script) == "npm test"
