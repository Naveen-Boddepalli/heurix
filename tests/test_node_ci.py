"""Existing user workflows that already gate a standalone Node suite."""

from __future__ import annotations

from pathlib import Path

import pytest
from ruamel.yaml import YAML

from cli_runner import CliRunner
from heurix.cli import app
from heurix.detectors import analyze_repository
from heurix.synthesizers import synthesize_all

WORKFLOW = """# Preserve both checks
on: [push, pull_request]
jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - run: node --check src/main.js && node --test
"""


@pytest.fixture
def workflow(tmp_path: Path) -> Path:
    (tmp_path / "main.test.js").write_text("require('node:test')('ok', () => {});", encoding="utf-8")
    path = tmp_path / ".github/workflows/verify.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(WORKFLOW, encoding="utf-8")
    return path


def test_preserve_existing_checks(tmp_path: Path, workflow: Path) -> None:
    runner = CliRunner()
    args = ["--path", str(tmp_path)]
    for _ in range(2):
        result = runner.invoke(app, ["generate", "--yes", "--strict", *args])
        assert result.exit_code == 0 and "verify.yaml" in result.output, result.output
        assert list(workflow.parent.iterdir()) == [workflow]
        assert workflow.read_bytes() == WORKFLOW.encode()
        check = runner.invoke(app, ["check", *args])
        assert check.exit_code == 0 and "Zero Drift" in check.output, check.output

    workflow.write_text(WORKFLOW.replace(" && node --test", ""), encoding="utf-8")
    check = runner.invoke(app, ["check", *args])
    assert check.exit_code == 1 and "ci.yml" in check.output
    assert runner.invoke(app, ["generate", "--yes", "--strict", *args]).exit_code == 0
    assert "node --test" in workflow.with_name("ci.yml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("[push, pull_request]", "[workflow_dispatch]"),
        ("[push, pull_request]", "[pull_request]"),
        ("[push, pull_request]", "{push: {paths: ['docs/**']}, pull_request: {}}"),
        ("runs-on:", "if: false\n    runs-on:"),
        ("runs-on:", "continue-on-error: true\n    runs-on:"),
        ("- run:", "- if: false\n        run:"),
        ("- run:", "- continue-on-error: true\n        run:"),
        ("- run:", "- working-directory: other\n        run:"),
        ("- run:", "- shell: python\n        run:"),
        ("actions/checkout", "actions/setup-node"),
        ("node --test", "echo node --test"),
        ("node --test", "node --test || true"),
        ("node --test", "node --test other.js"),
        ("node --test", "node --test-reporter tap"),
        ("node --test", "echo ok # node --test"),
        ("node --test", "node --check other.js"),
    ],
)
def test_insufficient_coverage(tmp_path: Path, workflow: Path, old: str, new: str) -> None:
    workflow.write_text(WORKFLOW.replace(old, new), encoding="utf-8")
    assert ".github/workflows/ci.yml" in synthesize_all(analyze_repository(tmp_path))


def test_mapping_events_and_separate_steps(tmp_path: Path, workflow: Path) -> None:
    content = WORKFLOW.replace("[push, pull_request]", "\n  push:\n  pull_request:").replace(" && ", "\n      - run: ")
    workflow.write_text(content, encoding="utf-8")
    assert ".github/workflows/ci.yml" not in synthesize_all(analyze_repository(tmp_path))
    (tmp_path / ".heurix.toml").write_text('[ci]\nworkflow = "custom.yml"\n', encoding="utf-8")
    assert ".github/workflows/custom.yml" in synthesize_all(analyze_repository(tmp_path))


@pytest.mark.parametrize(
    "replacement",
    [
        "",
        "run: echo node --test",
        "run: node --test || true",
        "if: false\n        run: node --test",
        "continue-on-error: true\n        run: node --test",
        "working-directory: other\n        run: node --test",
    ],
)
def test_generated_suite_drift(tmp_path: Path, replacement: str) -> None:
    (tmp_path / "test.js").write_text("require('node:test')('ok', () => {});", encoding="utf-8")
    runner = CliRunner()
    args = ["--path", str(tmp_path)]
    generate = ["generate", "--yes", "--strict", *args]
    assert runner.invoke(app, generate).exit_code == 0
    workflow = tmp_path / ".github/workflows/ci.yml"
    original = workflow.read_text(encoding="utf-8")
    if replacement:
        changed = original.replace("run: node --test", replacement)
    else:
        changed = original.split("      - name: Run tests (node)")[0]
    assert changed != original
    workflow.write_text(changed, encoding="utf-8")
    check = runner.invoke(app, ["check", *args])
    assert check.exit_code == 1 and "node --test" in check.output, check.output
    if not replacement:
        assert runner.invoke(app, generate).exit_code == 0
        assert "run: node --test" in workflow.read_text(encoding="utf-8")
        assert runner.invoke(app, ["check", *args]).exit_code == 0


@pytest.mark.parametrize(
    ("workflow_run", "job_run", "step_options", "covered"),
    [
        ({"shell": "bash"}, {}, {}, True),
        ({}, {"working-directory": "./"}, {}, True),
        ({"working-directory": "docs"}, {"working-directory": "."}, {}, True),
        ({"shell": "python"}, {"working-directory": "./"}, {"shell": "sh"}, True),
        ({"working-directory": "docs"}, {"shell": "bash"}, {}, False),
        ({"shell": "bash"}, {"shell": "python"}, {}, False),
        ({}, {"working-directory": "docs"}, {"working-directory": "."}, True),
        ({"working-directory": "."}, {}, {"working-directory": "docs"}, False),
    ],
)
def test_node_ci_run_defaults(
    tmp_path: Path, workflow: Path, workflow_run: dict, job_run: dict, step_options: dict, covered: bool
) -> None:
    yaml = YAML()
    doc = yaml.load(workflow)
    job = doc["jobs"]["verify"]
    if workflow_run:
        doc["defaults"] = {"run": workflow_run}
    if job_run:
        job["defaults"] = {"run": job_run}
    job["steps"][-1].update(step_options)
    yaml.dump(doc, workflow)
    outputs = synthesize_all(analyze_repository(tmp_path))
    assert (".github/workflows/ci.yml" not in outputs) == covered


def test_check_respects_default_shell_and_directory(tmp_path: Path) -> None:
    (tmp_path / "test.js").write_text("require('node:test')('ok', () => {});", encoding="utf-8")
    runner = CliRunner()
    args = ["--path", str(tmp_path)]
    assert runner.invoke(app, ["generate", "--yes", *args]).exit_code == 0
    workflow = tmp_path / ".github/workflows/ci.yml"
    original = workflow.read_text(encoding="utf-8")
    for directory, expected in [(".", 0), ("docs", 1)]:
        defaults = f"defaults:\n  run:\n    shell: bash\n    working-directory: {directory}\n"
        workflow.write_text(original + "\n" + defaults, encoding="utf-8")
        check = runner.invoke(app, ["check", *args])
        assert check.exit_code == expected, check.output
