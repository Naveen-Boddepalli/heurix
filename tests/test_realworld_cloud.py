"""
Tests for scripts/realworld/cloud.py: the parts that need no network or GitHub account.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

_DIR = Path(__file__).resolve().parents[1] / "scripts" / "realworld"
sys.path.insert(0, str(_DIR))
_spec = importlib.util.spec_from_file_location("realworld_cloud", _DIR / "cloud.py")
assert _spec is not None and _spec.loader is not None
cloud = importlib.util.module_from_spec(_spec)
sys.modules["realworld_cloud"] = cloud
_spec.loader.exec_module(cloud)

SHA = "a" * 40


def test_shipped_cloud_list_is_pinned():
    repos = cloud.read_cloud_list(cloud.DEFAULT_LIST, cloud.read_repos(cloud.DEFAULT_REPOS))
    assert len(repos) == 12
    assert all(len(r.sha) == 40 for r in repos)


def test_cloud_list_rejects_unpinned_repos(tmp_path):
    path = tmp_path / "cloud.txt"
    path.write_text("# subset\nsomeone/else  # not pinned\n")
    with pytest.raises(SystemExit, match="not pinned"):
        cloud.read_cloud_list(path, [cloud.Repo("pallets/flask", SHA)])


def test_scratch_name():
    assert cloud.scratch_name(cloud.Repo("BurntSushi/ripgrep", SHA)) == "hx-e2e-burntsushi-ripgrep"


def test_keep_only_ci_removes_other_workflows_and_dependabot(tmp_path):
    wf = tmp_path / ".github" / "workflows"
    (wf / "shared").mkdir(parents=True)
    (wf / "shared" / "action.yml").write_text("x")
    (wf / "CI.yml").write_text("name: CI\n")
    (wf / "release.yml").write_text("name: Release\n")
    (tmp_path / ".github" / "dependabot.yml").write_text("version: 2\n")
    ci, removed = cloud.keep_only_ci(tmp_path)
    assert ci == wf / "CI.yml"
    assert sorted(p.name for p in wf.iterdir()) == ["CI.yml"]
    assert not (tmp_path / ".github" / "dependabot.yml").exists()
    assert removed == [".github/workflows/release.yml", ".github/workflows/shared", ".github/dependabot.yml"]


def test_keep_only_ci_without_a_ci_workflow(tmp_path):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "deploy.yml").write_text("x")
    ci, removed = cloud.keep_only_ci(tmp_path)
    assert ci is None
    assert removed == [".github/workflows/deploy.yml"]


@pytest.mark.parametrize(
    ("workflow", "branch"),
    [
        ("on:\n  push:\n    branches: [main, master]\n", "main"),
        ("on:\n  push:\n    branches: ['release/*', develop]\n", "develop"),
        ("on: [push, pull_request]\n", "main"),
        ("on:\n  pull_request:\n", "main"),
        ("name: CI\n", "main"),
    ],
)
def test_push_branch(workflow, branch):
    assert cloud.push_branch(workflow) == branch


def test_summarize_jobs_counts_bills_and_names_failed_steps():
    jobs = [
        {
            "name": "test",
            "conclusion": "success",
            "databaseId": 1,
            "startedAt": "2026-12-10T10:00:00Z",
            "completedAt": "2026-12-10T10:02:01Z",
            "steps": [],
        },
        {
            "name": "lint",
            "conclusion": "failure",
            "databaseId": 2,
            "startedAt": "2026-12-10T10:00:00Z",
            "completedAt": "2026-12-10T10:00:30Z",
            "steps": [
                {"name": "Checkout repository", "conclusion": "success"},
                {"name": "Lint code (rust)", "conclusion": "failure"},
                {"name": "Run tests (rust)", "conclusion": "skipped"},
            ],
        },
        {"name": "e2e", "conclusion": "skipped", "databaseId": 3, "steps": []},
    ]
    s = cloud.summarize_jobs(jobs)
    assert (s["total"], s["success"], s["failure"], s["other"]) == (3, 1, 1, 1)
    assert s["minutes"] == 3 + 1  # 2m01s rounds up to 3, 30s to 1, the skipped job bills nothing
    assert s["failed"] == [{"job": "lint", "id": 2, "conclusion": "failure", "step": "Lint code (rust)"}]


def test_scorecard_lists_failures_and_totals():
    rows = [
        {
            "slug": "a/ok",
            "run_conclusion": "success",
            "summary": {"total": 2, "success": 2, "failure": 0, "other": 0, "minutes": 5, "failed": []},
            "upstream": "success=10",
        },
        {
            "slug": "b/bad",
            "run_conclusion": "failure",
            "summary": {
                "total": 1,
                "success": 0,
                "failure": 1,
                "other": 0,
                "minutes": 7,
                "failed": [{"job": "test", "id": 9, "conclusion": "failure", "step": "Run tests (cpp)"}],
            },
            "upstream": "failure=1",
        },
        {"slug": "c/none"},
    ]
    text = cloud.scorecard(rows)
    assert "| b/bad | failure | 0/1 | test: Run tests (cpp) | 7 | failure=1 |" in text
    assert "| c/none | no run | - | - | - | - |" in text
    assert "1/3 runs passed; 12 billed minutes" in text


def test_commit_all_keeps_files_that_match_gitignore(tmp_path, monkeypatch):
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "Test")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "test@example.invalid")
    # redis tracks deps/jemalloc/configure although its .gitignore lists /configure.
    (tmp_path / "deps").mkdir()
    (tmp_path / "deps" / ".gitignore").write_text("/configure\n")
    (tmp_path / "deps" / "configure").write_text("#!/bin/sh\n")
    (tmp_path / "README").write_text("x\n")
    sha = cloud.commit_all(tmp_path, "main", "test")
    assert len(sha) == 40
    files = subprocess.run(["git", "-C", str(tmp_path), "ls-files"], capture_output=True, text=True).stdout.split()
    assert sorted(files) == ["README", "deps/.gitignore", "deps/configure"]


def test_manifest_pins_status_and_collect_to_one_batch(tmp_path, monkeypatch):
    repo = cloud.read_repos(cloud.DEFAULT_REPOS)[0]
    manifest = tmp_path / "run.json"
    entry = {"repo": "owner/scratch", "commit": SHA, "slug": repo.slug, "sha": repo.sha}
    cloud.save_state(manifest, {repo.name: entry})
    cloud.save_state(tmp_path / "cloud/state.json", {repo.name: {**entry, "commit": "b" * 40}})
    observed = []
    monkeypatch.setattr(cloud, "latest_run", lambda e: observed.append(e["commit"]))
    monkeypatch.setattr(cloud, "upstream_ci", lambda r: "none")
    for cmd in ("status", "collect"):
        assert cloud.main([cmd, "--cache", str(tmp_path), "--manifest", str(manifest)]) == 0
    assert observed == [SHA, SHA]
    with pytest.raises(SystemExit):
        cloud.main(["archive", "--manifest", str(manifest)])


def test_colored_job_logs_are_retried_and_sanitized(monkeypatch):
    def fake_run(cmd):
        if "--allow-escape-sequences" not in cmd:
            return {"rc": 1, "err": "pass --allow-escape-sequences"}
        return {"rc": 0, "out": "\x1b[31mbun: not found\x1b[0m\n"}

    monkeypatch.setattr(cloud, "run_cmd", fake_run)
    assert cloud.failed_log_tail("owner/repo", 123) == "bun: not found"


def test_push_creates_a_separate_manifest_for_each_batch(tmp_path, monkeypatch):
    repo = cloud.read_cloud_list(cloud.DEFAULT_LIST, cloud.read_repos(cloud.DEFAULT_REPOS))[0]
    commits = iter([SHA, "b" * 40])
    monkeypatch.setattr(cloud, "gh", lambda *args: "owner")
    monkeypatch.setattr(cloud, "run_cmd", lambda *args, **kwargs: {"rc": 0, "out": "0.7.0"})
    monkeypatch.setattr(cloud, "stage", lambda *args: {"dir": str(tmp_path), "commit": next(commits), "branch": "main"})
    for _ in range(2):
        assert cloud.main(["push", "--yes", "--cache", str(tmp_path), "--hx", "hx", "--only", repo.slug]) == 0
    manifests = (tmp_path / "cloud/manifests").glob("*.json")
    assert {cloud.load_state(p)[repo.name]["commit"] for p in manifests} == {SHA, "b" * 40}


def test_staging_triggers_filtered_workflow_without_changing_jobs(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    workflow = "on:\n  push:\n    paths: ['.github/workflows/**']\njobs: {test: {runs-on: ubuntu-latest}}\n"
    repo = cloud.Repo("example/app", SHA)

    def generate(cmd, **kwargs):
        target = Path(cmd[-1]) / ".github/workflows/ci.yml"
        target.parent.mkdir(parents=True)
        target.write_text(workflow)
        return {"rc": 0}

    monkeypatch.setattr(cloud, "ensure_clone", lambda *args: source)
    monkeypatch.setattr(cloud, "run_cmd", generate)
    monkeypatch.setattr(cloud, "commit_all", lambda *args: SHA)
    args = cloud.argparse.Namespace(cache=tmp_path, hx="hx", timeout=10)
    copies = []
    for _ in range(2):
        result = cloud.stage(repo, args, "test")
        copies.append((Path(result["dir"]) / ".github/workflows/ci.yml").read_text())
    assert copies[0] != copies[1]
    assert all(cloud.YAML(typ="safe").load(s) == cloud.YAML(typ="safe").load(workflow) for s in copies)
