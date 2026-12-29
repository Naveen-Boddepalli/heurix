"""Exercise the default CLI even when the development extras are installed."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from ruamel.yaml import YAML


def _plain(root: Path, *args: str, code: int = 0) -> subprocess.CompletedProcess[str]:
    script = """
import sys
sys.modules['rich'] = sys.modules['questionary'] = None
from heurix.cli import app
app()
"""
    result = subprocess.run([sys.executable, "-c", script, *args], cwd=root, capture_output=True, text=True, input="")
    assert result.returncode == code, result.stdout + result.stderr
    assert "[bold" not in result.stdout and "[/dim]" not in result.stdout
    return result


def test_plain_help_and_errors(tmp_path: Path) -> None:
    help_text = _plain(tmp_path, "--help").stdout
    assert "Usage: hx" in help_text and "generate" in help_text
    options = _plain(tmp_path, "generate", "--help").stdout
    assert "--path" in options and "[default: .]" in options
    err = _plain(tmp_path, "generate", "--bogus", code=2)
    assert "No such option: --bogus" in err.stderr and not err.stdout


def test_plain_scan_diff_generate_and_check(tmp_path: Path) -> None:
    (tmp_path / "test.js").write_text("require('node:test')('example', () => {});", encoding="utf-8")
    scan = json.loads(_plain(tmp_path, "scan").stdout)
    assert scan["languages"][0]["test_cmd"] == "node --test"
    report = json.loads(_plain(tmp_path, "check", "--format", "json", code=1).stdout)
    assert report["findings"]
    for style in ("unified", "side-by-side"):
        diff = _plain(tmp_path, "diff", "--diff-style", style).stdout
        assert "Diff Preview" in diff and "node --test" in diff
    assert not (tmp_path / ".github").exists()
    output = _plain(tmp_path, "generate", "--yes", "--strict").stdout
    assert "Codebase Scan" in output and "Synthesized Configurations" in output
    workflow = YAML(typ="safe").load(tmp_path / ".github/workflows/ci.yml")
    assert workflow["jobs"]["test"]["steps"][-1]["run"] == "node --test"
    assert "Zero Drift" in _plain(tmp_path, "check").stdout


def test_plain_literal_text_and_confirmation(monkeypatch, capsys) -> None:
    from heurix.ui.plain import Confirm, Console, Panel, Text, escape

    console = Console()
    console.print(Panel(Text("- [green]literal[/green]"), title=escape("diff [red]")))
    assert capsys.readouterr().out == "diff [red]\n- [green]literal[/green]\n"
    answers = iter(["maybe", "no", "", "yes"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert not Confirm.ask("Apply?", default=True, console=console)
    assert "Please answer" in capsys.readouterr().out
    assert Confirm.ask("Apply?", default=True, console=console)
    assert Confirm.ask("Apply?", default=False, console=console)
