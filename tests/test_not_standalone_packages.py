"""Folders whose manifest only means something to a larger project."""

from __future__ import annotations

from pathlib import Path

import pytest

from heurix.core.context import ProjectContext
from heurix.detectors import analyze_repository


def _scan(root: Path, files: dict[str, str]) -> ProjectContext:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return analyze_repository(root)


def _packages(root: Path, files: dict[str, str]) -> set[str]:
    return {package.path for package in _scan(root, files).monorepo_packages}


def test_cmake_fragments_are_not_packages(tmp_path: Path) -> None:
    # opencv/opencv_contrib: modules/* are built from OpenCV's own tree.
    files = {
        "modules/face/CMakeLists.txt": "ocv_define_module(face opencv_core)\n# project(face)\n",
        "modules/face/src/a.cpp": "int a;\n",
        "tools/viewer/CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\nProject (viewer CXX)\n",
        "tools/viewer/main.cpp": "int main() {}\n",
    }
    assert _packages(tmp_path, files) == {"tools/viewer"}


def test_vcpkg_without_cmake_is_not_a_package(tmp_path: Path) -> None:
    files = {"winbuild/vcpkg.json": "{}", "winbuild/a.sln": "", "app/vcpkg.json": "{}", "app/a.cpp": "int a;\n"}
    files["app/CMakeLists.txt"] = "project(app)\n"
    assert _packages(tmp_path, files) == {"app"}


@pytest.mark.parametrize(
    ("package", "found"),
    [
        ('{"type": "module", "version": "1.0.0"}', False),
        ('{"name": "web"}', True),
        ('{"scripts": {"test": "vitest run"}}', True),
        ('{"dependencies": {"left-pad": "1"}}', True),
    ],
)
def test_package_json_that_only_sets_the_module_type(tmp_path: Path, package: str, found: bool) -> None:
    files = {"package.json": '{"name": "root", "scripts": {"test": "jest"}}', "src/package.json": package}
    assert ("src" in _packages(tmp_path, files)) is found


def test_python_extension_with_a_makefile_is_not_a_cpp_project(tmp_path: Path) -> None:
    # python-pillow/Pillow
    files = {
        "setup.py": "from setuptools import Extension, setup\nsetup(ext_modules=[Extension('a', ['src/a.c'])])\n",
        "Makefile": "test:\n\tpython3 -m pytest\n",
        "src/a.c": "int a;\n",
    }
    assert [lang.language for lang in _scan(tmp_path, files).languages] == ["python"]
