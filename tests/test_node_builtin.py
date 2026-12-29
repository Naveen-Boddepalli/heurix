"""Manifest-free Node test discovery and generated CI (issue #79)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from cli_runner import CliRunner
from heurix.cli import app
from heurix.detectors import analyze_repository


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("test.js", "const test = require('node:test');"),
        ("test/sub/suite.mjs", "import {\n test as it\n} from 'node:test';"),
        ("test-api.cjs", 'require("node:test")'),
        ("lib/api-test.mjs", 'import test from "node:test";'),
        ("api_test.js", "const { test } = await import('node:test');"),
    ],
)
def test_builtin_node(tmp_path: Path, path: str, source: str) -> None:
    file = tmp_path / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source, encoding="utf-8")
    (tmp_path / ".nvmrc").write_text("22", encoding="utf-8")
    node = analyze_repository(tmp_path).get_language("node")
    assert node and node.runtime_version == "22.x"
    assert node.test_cmd == "node --test" and node.unit_test_runner == "node:test"
    assert not node.install_cmd and not node.cache_dependency_path


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("app.js", "require('node:test')"),
        ("tests/app.spec.js", "require('node:test')"),
        ("app.test.js", "test('example', () => {});"),
        ("test/example.js", "// require('node:test')\n/* import test from 'node:test' */"),
        ("example.test.js", """const sample = "require('node:test')";"""),
        ("example.test.js", "require('node:test/reporters')"),
        ("fixtures/example.test.js", "require('node:test')"),
        (".github/scripts/example.test.js", "require('node:test')"),
        ("lib/.hidden/test/example.js", "require('node:test')"),
        (".example.test.js", "require('node:test')"),
    ],
)
def test_no_builtin_node(tmp_path: Path, path: str, source: str) -> None:
    file = tmp_path / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source, encoding="utf-8")
    assert analyze_repository(tmp_path).get_language("node") is None


def test_hidden_test_does_not_mask_a_discoverable_one(tmp_path: Path) -> None:
    for path in (".github/scripts/a.test.js", "test/b.test.js"):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("require('node:test')", encoding="utf-8")
    context = analyze_repository(tmp_path)
    node = context.get_language("node")
    assert node and node.test_cmd == "node --test"
    assert any("node:test in test/b.test.js" in line for line in context.explain_log)


def test_package_script_takes_precedence(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"scripts":{"test":"custom"}}', encoding="utf-8")
    (tmp_path / "example.test.js").write_text("require('node:test')", encoding="utf-8")
    node = analyze_repository(tmp_path).get_language("node")
    assert node and node.test_cmd == "npm test" and node.install_cmd == "npm install"


@pytest.mark.parametrize("flags", [[], ["--allow-empty"]])
def test_generated_node_job(tmp_path: Path, flags: list[str]) -> None:
    suite = tmp_path / "test/example.test.js"
    suite.parent.mkdir()
    suite.write_text('require("node:test")("example", () => {});', encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(app, ["generate", "--path", str(tmp_path), "--yes", *flags])
    assert result.exit_code == 0, result.output
    yaml = YAML(typ="safe")
    workflow = yaml.load(tmp_path / ".github/workflows/ci.yml")
    job = workflow["jobs"]["test"]
    assert not job.get("continue-on-error")
    steps = job["steps"]
    assert not any(step.get("continue-on-error") for step in steps)
    setup = next(step for step in steps if step.get("uses", "").startswith("actions/setup-node@"))
    assert set(setup["with"]) == {"node-version"}
    commands = [step["run"] for step in steps if "run" in step]
    assert commands == ["node --test"]
    updates = yaml.load(tmp_path / ".github/dependabot.yml")["updates"]
    assert all(entry["package-ecosystem"] != "npm" for entry in updates)
    check = runner.invoke(app, ["check", "--path", str(tmp_path)])
    assert check.exit_code == 0 and "Zero Drift" in check.output, check.output

    if shutil.which("node") is None:
        pytest.skip("Running the generated command requires Node.js")
    command = commands[0].split()
    passed = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert passed.returncode == 0 and "example" in passed.stdout
    suite.write_text('require("node:test")("example", () => require("node:assert").fail("broken"));', encoding="utf-8")
    failed = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert failed.returncode != 0 and "broken" in failed.stdout
