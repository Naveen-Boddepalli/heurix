"""
Generated CI that failed when it ran on GitHub Actions (2026-12-10): `go test -cover` breaking
tests that run built binaries (cli/cli), clippy made fatal in a project that never runs it
(ripgrep), workspace packages tested before the workspace packages they import were built (Hono),
Playwright run without browsers (FastAPI template), Kubernetes YAML the repository's formatter
rejects (bakerydemo) and `.env.example` placeholders copied into the build (Vercel Commerce).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from heurix.detectors import analyze_repository
from heurix.synthesizers.github_actions import GitHubActionsSynthesizer


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _ci(root: Path) -> dict[str, Any]:
    context = analyze_repository(root)
    rendered = GitHubActionsSynthesizer().synthesize(context)[".github/workflows/ci.yml"]
    return YAML(typ="safe").load(rendered)


def _runs(doc: dict[str, Any], job: str) -> list[str]:
    return [s["run"] for s in doc["jobs"][job]["steps"] if "run" in s]


# --- F1 · cli/cli: `go test -cover` --------------------------------------------------------------


def test_cli_go_tests_run_without_cover(tmp_path: Path):
    # With -cover, binaries the tests build print "GOCOVERDIR not set" on stderr, failing every
    # test that compares a subprocess's stderr (about 25 in cli/cli).
    root = _write(tmp_path, {"go.mod": "module github.com/cli/cli/v2\n\ngo 1.25\n", "main.go": "package main\n"})
    runs = _runs(_ci(root), "test")
    assert "go test -v -race ./..." in runs
    assert not any("-cover" in run for run in runs)
