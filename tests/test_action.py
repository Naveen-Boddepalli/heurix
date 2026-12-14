"""
The composite GitHub Action in action.yml: inputs are wired through env, never expanded into scripts.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from ruamel.yaml import YAML

REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION = YAML(typ="safe").load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
STEPS = ACTION["runs"]["steps"]
CHECK_STEP = next(s for s in STEPS if s.get("id") == "check")
REPORT_STEP = next(s for s in STEPS if s.get("id") == "report")
GATE_STEP = STEPS[-1]
INPUTS = {"path", "security", "format", "output-file", "fail-on-findings", "version"}
BOT_INPUTS = {"comment", "fix-pr", "fix-branch", "token"}
BIN = Path(sys.executable).parent
unix_only = pytest.mark.skipif(sys.platform == "win32", reason="the action supports Linux and macOS runners")


def test_action_is_composite_with_documented_inputs():
    assert ACTION["runs"]["using"] == "composite"
    assert set(ACTION["inputs"]) == INPUTS | BOT_INPUTS
    assert ACTION["outputs"]["exit-code"]["value"] == "${{ steps.check.outputs.exit-code }}"
    assert ACTION["outputs"]["pull-request-url"]["value"] == "${{ steps.fix.outputs.pull-request-url }}"
    # The bot modes are opt-in.
    assert ACTION["inputs"]["comment"]["default"] == ACTION["inputs"]["fix-pr"]["default"] == "false"
    assert GATE_STEP["name"] == "Fail on findings"
    docs = (REPO_ROOT / "docs" / "drift-detection.md").read_text(encoding="utf-8")
    for name in ACTION["inputs"]:
        assert f"| `{name}` |" in docs


def test_action_scripts_never_expand_expressions():
    # Inputs reach the scripts only through env:, so a crafted input can't inject shell code.
    used_inputs: set[str] = set()
    for step in STEPS:
        assert step["shell"] == "bash"
        assert "${{" not in step["run"]
        for value in step.get("env", {}).values():
            used_inputs.update(re.findall(r"\binputs\.([\w-]+)", value))
    assert used_inputs == set(ACTION["inputs"])


def _python_repo(root: Path, *, drift: bool = False) -> Path:
    root.mkdir()
    (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (root / "requirements.txt").write_text("requests\n", encoding="utf-8")
    hx = [sys.executable, "-m", "heurix.cli"]
    subprocess.run([*hx, "generate", "--path", str(root), "--yes", "--no-explain", "--no-k8s"], check=True)
    if drift:
        (root / "requirements.txt").write_text("requests\npsycopg2\n", encoding="utf-8")
    return root


def _env(**extra: str) -> dict[str, str]:
    return {**os.environ, "PATH": f"{BIN}{os.pathsep}{os.environ.get('PATH', '')}", **extra}


def _run_step(step: dict, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True)


def _outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)


@unix_only
@pytest.mark.parametrize(
    ("repo_has_drift", "fail_on_findings", "fmt", "step_code", "hx_code"),
    [
        (False, "true", "text", 0, "0"),
        (True, "true", "text", 1, "1"),
        (True, "false", "json", 0, "1"),
        (False, "false", "xml", 2, "2"),
    ],
)
def test_check_step_exit_codes(tmp_path, repo_has_drift, fail_on_findings, fmt, step_code, hx_code):
    """Run the action's check and gate steps with the real hx, as the runner would."""
    repo = _python_repo(tmp_path / "repo", drift=repo_has_drift)
    output = tmp_path / "github_output"
    output.touch()
    env = _env(
        GITHUB_OUTPUT=str(output),
        HX_PATH=str(repo),
        HX_SECURITY="true",
        HX_FORMAT=fmt,
        HX_OUTPUT_FILE=str(tmp_path / "report"),
    )
    result = _run_step(CHECK_STEP, env)
    assert output.read_text(encoding="utf-8").strip() == f"exit-code={hx_code}"
    if hx_code == "2":
        # Bad input fails the check step itself.
        assert result.returncode == 2, result.stderr
        return
    # Findings fail the last step, so the comment and fix steps run first.
    assert result.returncode == 0, result.stderr
    gate = _run_step(GATE_STEP, _env(HX_CODE=hx_code, HX_FAIL=fail_on_findings))
    assert gate.returncode == step_code


@unix_only
@pytest.mark.parametrize(("drift", "count"), [(False, "0"), (True, "1")])
def test_report_step_writes_markdown_and_counts_drift(tmp_path, drift, count):
    repo = _python_repo(tmp_path / "repo", drift=drift)
    output, summary = tmp_path / "out", tmp_path / "summary"
    output.touch()
    env = _env(
        GITHUB_OUTPUT=str(output),
        GITHUB_STEP_SUMMARY=str(summary),
        RUNNER_TEMP=str(tmp_path),
        HX_PATH=str(repo),
        HX_SECURITY="true",
        HX_COMMENT="false",
        HX_FIX="true",
    )
    result = _run_step(REPORT_STEP, env)
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = _outputs(output)
    assert outputs["drift"] == count
    report = Path(outputs["file"]).read_text(encoding="utf-8")
    assert report.startswith("### Heurix check")
    assert summary.read_text(encoding="utf-8") == report


def test_report_step_does_nothing_unless_a_bot_mode_is_on(tmp_path):
    output = tmp_path / "out"
    env = _env(GITHUB_OUTPUT=str(output), HX_PATH="missing", HX_SECURITY="true", HX_COMMENT="false", HX_FIX="false")
    assert _run_step(REPORT_STEP, env).returncode == 0
    assert not output.exists()


# A stand-in for the GitHub CLI: logs each call and answers from GH_STUB_* variables.
GH_STUB = """#!/usr/bin/env bash
printf '%s\n' "$*" >> "$GH_STUB_LOG"
case "$1 $2" in
  "pr list") printf '%s' "${GH_STUB_PR_URL:-}" ;;
  "pr create") echo "https://github.com/o/r/pull/7" ;;
  "api --paginate") printf '%s' "${GH_STUB_COMMENT_ID:-}" ;;
esac
for arg in "$@"; do
  if [ "${prev:-}" = "--input" ]; then cat "$arg" >> "$GH_STUB_LOG"; echo >> "$GH_STUB_LOG"; fi
  prev="$arg"
done
"""


def _gh_stub(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(GH_STUB, encoding="utf-8")
    gh.chmod(0o755)
    return bin_dir, tmp_path / "gh.log"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _fix_pr_env(tmp_path: Path, repo: Path, *, drift: str, **extra: str) -> dict[str, str]:
    stub_bin, log = _gh_stub(tmp_path)
    report = tmp_path / "report.md"
    report.write_text("### Heurix check\n", encoding="utf-8")
    env = _env(
        GITHUB_EVENT_NAME="push",
        GITHUB_REF="refs/heads/main",
        GITHUB_REF_NAME="main",
        GITHUB_REF_TYPE="branch",
        GITHUB_SERVER_URL=f"file://{tmp_path}",
        GITHUB_REPOSITORY="remote",
        GITHUB_OUTPUT=str(tmp_path / "out"),
        GITHUB_STEP_SUMMARY=str(tmp_path / "summary"),
        RUNNER_TEMP=str(tmp_path / "runner"),
        HX_PATH=str(repo),
        HX_BRANCH="heurix/fix",
        HX_DRIFT=drift,
        HX_REPORT=str(report),
        GH_TOKEN="test-token",
        GH_STUB_LOG=str(log),
        **extra,
    )
    env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
    (tmp_path / "runner").mkdir(exist_ok=True)
    return env


def _checkout_with_drift(tmp_path: Path) -> Path:
    """A clone of a repository whose CI workflow no longer matches its requirements."""
    repo = _python_repo(tmp_path / "work", drift=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(tmp_path / "remote.git")], check=True)
    return repo


def _run_fix_pr(env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(REPO_ROOT / "action" / "fix-pr.sh")], env=env, capture_output=True, text=True)


@unix_only
def test_fix_pr_pushes_the_fix_and_opens_one_pull_request(tmp_path):
    repo = _checkout_with_drift(tmp_path)
    (repo / "heurix.sarif").write_text("{}", encoding="utf-8")  # left by an earlier step
    env = _fix_pr_env(tmp_path, repo, drift="1")

    result = _run_fix_pr(env)

    assert result.returncode == 0, result.stdout + result.stderr
    remote = tmp_path / "remote.git"
    changed = _git(remote, "diff", "--name-only", "main", "heurix/fix").splitlines()
    assert changed == [".github/workflows/ci.yml"]
    assert "psycopg2" not in (repo / ".github/workflows/ci.yml").read_text(encoding="utf-8")  # checkout untouched
    log = (tmp_path / "gh.log").read_text(encoding="utf-8")
    assert "pr create --repo" in log and "--base main --head heurix/fix" in log
    assert _outputs(tmp_path / "out")["pull-request-url"] == "https://github.com/o/r/pull/7"
    assert "```diff" in (tmp_path / "summary").read_text(encoding="utf-8")
    assert not _git(repo, "worktree", "list").count("heurix-fix")

    # A second run with the same fix and the pull request still open changes nothing.
    tip = _git(remote, "rev-parse", "heurix/fix")
    (tmp_path / "gh.log").unlink()
    result = _run_fix_pr({**env, "GH_STUB_PR_URL": "https://github.com/o/r/pull/7"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "already has these changes" in result.stdout
    assert _git(remote, "rev-parse", "heurix/fix") == tip
    assert "pr create" not in (tmp_path / "gh.log").read_text(encoding="utf-8")


@unix_only
def test_fix_pr_closes_its_pull_request_when_drift_is_gone(tmp_path):
    repo = _checkout_with_drift(tmp_path)
    env = _fix_pr_env(tmp_path, repo, drift="0", GH_STUB_PR_URL="https://github.com/o/r/pull/7")

    result = _run_fix_pr(env)

    assert result.returncode == 0, result.stdout + result.stderr
    log = (tmp_path / "gh.log").read_text(encoding="utf-8")
    assert "pr close https://github.com/o/r/pull/7 --delete-branch" in log


@unix_only
@pytest.mark.parametrize(
    ("event", "ref_name", "ref_type"),
    [("pull_request", "main", "branch"), ("push", "v1.0.0", "tag"), ("push", "heurix/fix", "branch")],
)
def test_fix_pr_skips_pull_requests_tags_and_its_own_branch(tmp_path, event, ref_name, ref_type):
    repo = _checkout_with_drift(tmp_path)
    env = _fix_pr_env(tmp_path, repo, drift="1")
    env.update(GITHUB_EVENT_NAME=event, GITHUB_REF_NAME=ref_name, GITHUB_REF_TYPE=ref_type)

    result = _run_fix_pr(env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Skipped" in result.stdout
    assert not (tmp_path / "gh.log").exists()


def _comment_env(tmp_path: Path, code: str, **extra: str) -> dict[str, str]:
    stub_bin, log = _gh_stub(tmp_path)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 12}}), encoding="utf-8")
    report = tmp_path / "report.md"
    report.write_text("### Heurix check\n\nfindings\n", encoding="utf-8")
    env = _env(
        **{
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_REPOSITORY": "o/r",
            "RUNNER_TEMP": str(tmp_path),
            "HX_CODE": code,
            "HX_REPORT": str(report),
            "GH_TOKEN": "test-token",
            "GH_STUB_LOG": str(log),
            **extra,
        }
    )
    env["PATH"] = f"{stub_bin}{os.pathsep}{env['PATH']}"
    return env


def _run_comment(env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(REPO_ROOT / "action" / "pr-comment.sh")], env=env, capture_output=True, text=True
    )


@unix_only
@pytest.mark.parametrize(
    ("code", "existing", "call"),
    [
        ("1", "", "api -X POST repos/o/r/issues/12/comments"),
        ("1", "99", "api -X PATCH repos/o/r/issues/comments/99"),
        ("0", "99", "api -X PATCH repos/o/r/issues/comments/99"),  # says the findings are fixed
        ("0", "", None),  # a clean pull request gets no comment
    ],
)
def test_pr_comment_posts_once_and_then_updates(tmp_path, code, existing, call):
    result = _run_comment(_comment_env(tmp_path, code, GH_STUB_COMMENT_ID=existing))

    assert result.returncode == 0, result.stdout + result.stderr
    log = (tmp_path / "gh.log").read_text(encoding="utf-8")
    if call is None:
        assert "-X" not in log
        return
    assert call in log
    body = json.loads(log.strip().splitlines()[-1])["body"]
    assert body.startswith("<!-- heurix-check -->\n### Heurix check")


@unix_only
def test_pr_comment_ignores_other_events(tmp_path):
    result = _run_comment(_comment_env(tmp_path, "1", GITHUB_EVENT_NAME="push"))
    assert result.returncode == 0
    assert not (tmp_path / "gh.log").exists()
