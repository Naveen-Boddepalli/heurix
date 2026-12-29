"""Jobs for tools a project only uses as a library or helper (vuejs/core, axios, node_exporter)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from heurix.core.context import ProjectContext
from heurix.detectors import analyze_repository


def _scan(root: Path, files: dict[str, str]) -> ProjectContext:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return analyze_repository(root)


def _package(scripts: dict[str, str], *dev: str) -> str:
    data: dict[str, Any] = {"name": "app", "scripts": scripts, "devDependencies": dict.fromkeys(dev, "1")}
    return json.dumps(data)


def test_playwright_as_a_vitest_browser_provider_is_not_an_e2e_suite(tmp_path: Path) -> None:
    package = _package({"test": "vitest"}, "vitest", "@vitest/browser-playwright", "playwright")
    node = _scan(tmp_path, {"package.json": package}).get_language("node")
    assert node and node.unit_test_runner == "vitest"
    assert node.e2e_test_runner is None and node.e2e_cmd is None


@pytest.mark.parametrize(
    ("scripts", "dev", "files"),
    [
        ({"test": "vitest"}, ("@playwright/test",), {}),
        ({"test": "vitest"}, ("playwright",), {"playwright.config.ts": "export default {}"}),
        ({"test": "vitest", "browser": "playwright test"}, ("playwright",), {}),
        ({"test": "vitest", "test:e2e": "node e2e/run.mjs"}, ("playwright",), {}),
    ],
)
def test_real_playwright_suites_are_still_found(
    tmp_path: Path, scripts: dict[str, str], dev: tuple[str, ...], files: dict[str, str]
) -> None:
    node = _scan(tmp_path, {"package.json": _package(scripts, *dev), **files}).get_language("node")
    assert node and node.e2e_test_runner == "playwright" and node.e2e_cmd


GO = {
    "go.mod": "module example.com/m\n\ngo 1.27\n",
    "Makefile": "all:\n\tgo build ./...\n",
    "collector/kvm.go": "package collector\n",
    "collector/kvm_bsd.c": "int x;\n",
    "collector/kvm_bsd.h": "extern int x;\n",
}


def test_cgo_helpers_are_not_a_cpp_project(tmp_path: Path) -> None:
    assert [lang.language for lang in _scan(tmp_path, GO).languages] == ["go"]


def test_c_sources_outside_go_packages_still_are(tmp_path: Path) -> None:
    context = _scan(tmp_path, {**GO, "native/main.c": "int main(void) { return 0; }\n"})
    assert {lang.language for lang in context.languages} == {"go", "cpp"}
