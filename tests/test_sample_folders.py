"""Sample and test-data folders must not get CI jobs (sharkdp/bat, go-chi/chi, pypa/pipx)."""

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


GO_MOD = "module example.com/m\n\ngo 1.27\n"
GO_MAIN = "package main\n\nfunc main() {}\n"


def test_go_samples_in_a_rust_project_get_no_job(tmp_path: Path) -> None:
    context = _scan(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "bat"\nversion = "1.0.0"\n',
            "src/main.rs": "fn main() {}\n",
            "tests/syntax-tests/source/Go/go.mod": GO_MOD,
            "tests/syntax-tests/source/Go/main.go": GO_MAIN,
        },
    )
    assert [lang.language for lang in context.languages] == ["rust"]
    assert not context.warnings


def test_go_files_without_a_module_are_reported_not_built(tmp_path: Path) -> None:
    context = _scan(tmp_path, {"tools/gen.go": GO_MAIN})
    assert context.get_language("go") is None
    assert any("tools/gen.go is not in a Go module" in warning for warning in context.warnings)


@pytest.mark.parametrize("folder", ["_examples/rest", "testdata/sample", "_example", "__fixtures__/app"])
def test_sample_modules_are_not_packages(tmp_path: Path, folder: str) -> None:
    context = _scan(
        tmp_path,
        {"go.mod": GO_MOD, "main.go": GO_MAIN, f"{folder}/go.mod": GO_MOD, f"{folder}/main.go": GO_MAIN},
    )
    assert not context.is_monorepo and not context.monorepo_packages
    assert context.get_language("go")


def test_other_underscore_folders_can_still_be_packages(tmp_path: Path) -> None:
    context = _scan(
        tmp_path, {"go.mod": GO_MOD, "main.go": GO_MAIN, "_tools/go.mod": GO_MOD, "_tools/main.go": GO_MAIN}
    )
    assert [package.path for package in context.monorepo_packages] == ["_tools"]
