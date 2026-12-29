"""Python versions the default runner can't install, or the project itself rules out."""

from __future__ import annotations

from pathlib import Path

import pytest

from heurix.core.context import LanguageContext
from heurix.detectors import analyze_repository

TOX = "[tox]\nenvlist = py38,py39,py310,py311\n"


def _python(root: Path, requires: str | None = None, **files: str) -> LanguageContext:
    project = '[project]\nname = "a"\nversion = "1"\n' + (f'requires-python = "{requires}"\n' if requires else "")
    contents = {"pyproject.toml": project, "tests/test_a.py": "def test_a(): pass\n"}
    contents |= {name.replace("__", "."): text for name, text in files.items()}
    for name, text in contents.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    python = analyze_repository(root).get_language("python")
    assert python is not None
    return python


def test_versions_missing_from_the_runner_are_left_out(tmp_path: Path) -> None:
    assert _python(tmp_path, tox__ini=TOX).matrix_versions == ["3.10", "3.11"]


def test_versions_requires_python_excludes_are_left_out(tmp_path: Path) -> None:
    # PyO3/maturin's test crates: an old tox.ini beside a newer requires-python.
    python = _python(tmp_path, ">=3.12", tox__ini=TOX)
    assert python.matrix_versions == [] and python.runtime_version == "3.12"


@pytest.mark.parametrize(("requires", "expected"), [(">=3.6", "3.10"), (">=3.9", "3.10"), (">=3.11", "3.11")])
def test_oldest_allowed_version_is_installable(tmp_path: Path, requires: str, expected: str) -> None:
    assert _python(tmp_path, requires).runtime_version == expected


@pytest.mark.parametrize(
    "files",
    [
        {"uv__lock": "version = 1\n"},
        {"__heurix__toml": '[engine]\nrunner = "ubuntu-22.04"\n'},
    ],
)
def test_uv_and_other_runners_keep_old_versions(tmp_path: Path, files: dict[str, str]) -> None:
    assert _python(tmp_path, tox__ini=TOX, **files).matrix_versions == ["3.8", "3.9", "3.10", "3.11"]


def test_versions_set_in_heurix_toml_are_kept(tmp_path: Path) -> None:
    policy = '[matrix]\npython = ["3.7", "3.9"]\n'
    assert _python(tmp_path, tox__ini=TOX, __heurix__toml=policy).matrix_versions == ["3.7", "3.9"]
