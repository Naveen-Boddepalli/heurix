"""
Tests for the real-world harness in scripts/realworld/run.py: repository list parsing, merge-damage
detection and issue flagging. Nothing here clones or runs heurix.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "realworld" / "run.py"
_spec = importlib.util.spec_from_file_location("realworld_run", _PATH)
assert _spec is not None and _spec.loader is not None
rw = importlib.util.module_from_spec(_spec)
sys.modules["realworld_run"] = rw
_spec.loader.exec_module(rw)

ORIGINAL = """\
name: CI
on:
  push:
    paths-ignore: ['docs/**']
jobs:
  test:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [ubuntu-latest, windows-latest]
        node-version: [18, 20, 22]
    steps:
      - uses: actions/checkout@v4
      - run: npm test
"""


def _steps(**overrides: dict) -> dict:
    keys = [
        "scan",
        "check",
        "check_sec_json",
        "check_sarif",
        "diff",
        "gen_merge",
        "check_after_merge",
        "gen_merge2",
        "gen_fresh",
        "check_after_fresh",
        "check_sec_after_fresh",
        "gen_fresh2",
    ]
    steps = {k: {"rc": 0, "secs": 0.1, "out": "", "err": "", "changed": []} for k in keys}
    steps["check_sec_json"]["json_ok"] = True
    steps["check_sarif"]["json_ok"] = True
    for key, value in overrides.items():
        steps[key].update(value)
    return steps


def _result(steps: dict | None = None, **merge: object) -> dict:
    m = {"had_ci": True, "damage": [], "new_files": [], "actionlint_new": []}
    m.update(merge)
    return {
        "name": "o_r",
        "slug": "o/r",
        "sha": "0" * 40,
        "steps": steps or _steps(),
        "merge": m,
        "fresh": {"jobs": 2, "lines": 40, "actionlint": []},
    }


def test_shipped_repo_list_parses():
    repos = rw.read_repos(rw.DEFAULT_REPOS)
    assert len(repos) >= 30
    assert len({r.name for r in repos}) == len(repos)


def test_read_repos_rejects_short_commits(tmp_path):
    path = tmp_path / "repos.txt"
    path.write_text("# comment\npallets/flask 49943b5a9441\n")
    with pytest.raises(SystemExit, match="40-character"):
        rw.read_repos(path)


def test_merge_that_only_adds_a_job_is_clean():
    merged = ORIGINAL + "  lint:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npm run lint\n"
    assert rw.merge_damage(ORIGINAL, merged) == []


def test_merge_that_rewrites_a_job_and_triggers_is_flagged():
    # The 0.6.0 Express takeover: matrix dropped, triggers narrowed.
    merged = ORIGINAL.replace("${{ matrix.os }}", "ubuntu-latest").replace(
        "    paths-ignore: ['docs/**']", "    paths: ['src/**']"
    )
    damage = rw.merge_damage(ORIGINAL, merged)
    assert "job 'test' changed" in damage
    assert "triggers (on:) changed" in damage
    assert any("original line(s) removed" in d for d in damage)


def test_merge_that_removes_a_job_is_flagged():
    merged = ORIGINAL.split("jobs:")[0] + "jobs:\n  build:\n    runs-on: ubuntu-latest\n    steps: []\n"
    assert "job 'test' removed" in rw.merge_damage(ORIGINAL, merged)


def test_clean_result_has_no_issues():
    assert rw.find_issues(_result()) == []


def test_issues_cover_crashes_exit_codes_idempotence_and_reports():
    steps = _steps(
        scan={"err": "Traceback (most recent call last):\n  boom"},
        gen_fresh={"rc": 1},
        gen_merge2={"changed": [".github/workflows/ci.yml"]},
        check_sarif={"json_ok": False},
    )
    issues = rw.find_issues(_result(steps, new_files=["CI.yml"], actionlint_new=["expression|undefined"]))
    text = "\n".join(issues)
    assert "crash or timeout in scan" in text
    assert "gen_fresh exited 1" in text
    assert "gen_merge2 not idempotent" in text
    assert "check_sarif output is not valid JSON" in text
    assert "new workflow file(s)" in text
    assert "new actionlint errors" in text


def test_report_compares_with_a_baseline(tmp_path):
    import json

    old = _result(_steps(gen_fresh={"rc": 1}))
    old["issues"] = rw.find_issues(old)
    (tmp_path / "o_r.json").write_text(json.dumps(old))
    new = _result()
    new["issues"] = []
    text = rw.report([new], tmp_path)
    assert "1/1 repositories with nothing flagged" in text
    assert "gen_fresh exit 1 -> 0" in text
    assert "fixed: gen_fresh exited 1" in text
