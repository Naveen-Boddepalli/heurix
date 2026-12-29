"""A script named test.py isn't a unittest suite: `unittest discover` finds nothing in it and fails."""

from pathlib import Path

import pytest

from heurix.core.context import LanguageContext, ProjectContext
from heurix.core.indexer import RepoIndexer
from heurix.detectors.python_detector import PythonDetector

# Modelled on curl/trurl's test.py: its own runner, with a class that happens to be called TestCase.
SCRIPT = """import json
import sys


class TestCase:
    def test(self):
        return True


if __name__ == "__main__":
    sys.exit(0 if TestCase().test() else 1)
"""


def _python(root: Path, files: dict[str, str]) -> LanguageContext | None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    context = ProjectContext(repo_name="demo", repo_root=str(root))
    PythonDetector().analyze(RepoIndexer(root), context)
    return next((lang for lang in context.languages if lang.language == "python"), None)


def test_standalone_script_gets_no_python_job(tmp_path: Path) -> None:
    assert _python(tmp_path, {"test.py": SCRIPT}) is None


def test_project_with_only_a_script_gets_no_test_step(tmp_path: Path) -> None:
    python = _python(tmp_path, {"requirements.txt": "requests\n", "test.py": SCRIPT})
    assert python is not None
    assert python.test_cmd is None


@pytest.mark.parametrize(
    "text",
    [
        "import unittest\n\n\nclass A(unittest.TestCase):\n    def test_a(self): pass\n",
        "import os, unittest\n",
        "from unittest import TestCase\n",
        "from base import ProjectCase\n\n\nclass A(ProjectCase):\n    def test_a(self): pass\n",
        "class A(\n    Base,\n): pass\n",
        "from suite import *\n",
        "def load_tests(loader, tests, pattern): return tests\n",
    ],
)
def test_real_unittest_files_keep_their_job(tmp_path: Path, text: str) -> None:
    python = _python(tmp_path, {"test.py": text})
    assert python is not None
    assert python.test_cmd == "python -m unittest discover"
