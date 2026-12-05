"""
Merges that damaged existing workflows in real repositories: a hand-written `test` job taken over
(Express), `paths` added beside `paths-ignore` (Hono), untouched lists re-indented (ripgrep),
blank lines dropped (pydantic), output that changed from run to run (Datasette) and `CI.yml`
handled differently on macOS and Linux (Axum).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from ruamel.yaml import YAML
from typer.testing import CliRunner

from heurix.cli import app
from heurix.core.paths import existing_variant
from heurix.detectors import analyze_repository, stable_repo_name

runner = CliRunner()
PYTHON_REPO = {
    "requirements.txt": "pytest\n",
    "test_app.py": "def test_ok():\n    assert True\n",
}


def _generate(repo: Path, *extra: str) -> str:
    res = runner.invoke(app, ["generate", "--path", str(repo), "--yes", "--no-explain", "--no-k8s", *extra])
    assert res.exit_code == 0, res.stdout
    return res.stdout


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# B4: output must not depend on hash seeds or the checkout folder's name
# ---------------------------------------------------------------------------

DATASETTE_LIKE = {
    "Dockerfile": "FROM python:3.12-slim\nEXPOSE 8001\nCMD datasette\n",
    "demos/apache-proxy/Dockerfile": "FROM httpd\nEXPOSE 80\n",
    "setup.py": "from setuptools import setup\nsetup(name='app')\n",
    "tests/test_app.py": "def test_ok():\n    assert True\n",
}


def test_root_dockerfile_comes_first_whatever_the_hash_seed(tmp_path: Path):
    repo = _write(tmp_path / "repo", DATASETTE_LIKE)
    script = (
        "import sys; from heurix.detectors import analyze_repository; "
        "print([c.exposed_ports for c in analyze_repository(sys.argv[1]).containers])"
    )
    outputs = set()
    for seed in ("0", "1", "2", "3", "4", "5"):
        result = subprocess.run(
            [sys.executable, "-c", script, str(repo)],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        )
        outputs.add(result.stdout.strip())
    assert outputs == {"[[8001], [80]]"}


def test_kubernetes_port_is_the_root_dockerfiles(tmp_path: Path):
    from heurix.synthesizers.kubernetes import KubernetesSynthesizer

    repo = _write(tmp_path / "repo", DATASETTE_LIKE)
    files = KubernetesSynthesizer().synthesize(analyze_repository(repo))
    deployment = next(content for path, content in files.items() if "deployment" in path)
    assert "containerPort: 8001" in deployment
    assert "containerPort: 80\n" not in deployment


def _git_config(root: Path, url: str) -> None:
    _write(root, {".git/config": f'[core]\n\tbare = false\n[remote "origin"]\n\turl = {url}\n'})


def test_repo_name_comes_from_the_origin_remote(tmp_path: Path):
    for folder, url in (
        ("simonw_datasette", "https://github.com/simonw/datasette.git"),
        ("copy-2", "git@github.com:simonw/datasette.git"),
        ("checkout", "ssh://git@github.com:22/simonw/datasette/"),
    ):
        root = tmp_path / folder
        _git_config(root, url)
        assert stable_repo_name(root) == "datasette", url


def test_repo_name_falls_back_to_the_folder(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert stable_repo_name(plain) == "plain"
    no_remote = tmp_path / "no-remote"
    _write(no_remote, {".git/config": "[core]\n\tbare = false\n"})
    assert stable_repo_name(no_remote) == "no-remote"
    broken = tmp_path / "broken"
    _write(broken, {".git/config": "not an ini file ["})
    assert stable_repo_name(broken) == "broken"


def test_repo_name_of_a_worktree_comes_from_the_main_repository(tmp_path: Path):
    main = tmp_path / "main"
    _git_config(main, "https://github.com/acme/widgets")
    _write(main, {".git/worktrees/feature/commondir": "../..\n"})
    worktree = tmp_path / "feature-checkout"
    _write(worktree, {".git": f"gitdir: {main / '.git' / 'worktrees' / 'feature'}\n"})
    assert stable_repo_name(worktree) == "widgets"


def test_kubernetes_names_match_in_clones_with_different_folder_names(tmp_path: Path):
    from heurix.synthesizers.kubernetes import KubernetesSynthesizer

    outputs = []
    for folder in ("simonw_datasette", "datasette-copy"):
        repo = _write(tmp_path / folder, DATASETTE_LIKE)
        _git_config(repo, "https://github.com/simonw/datasette.git")
        outputs.append(KubernetesSynthesizer().synthesize(analyze_repository(repo)))
    assert outputs[0] == outputs[1]
    assert any("name: datasette\n" in content for content in outputs[0].values())


# ---------------------------------------------------------------------------
# B5: `CI.yml` / `ci.yaml` are the same workflow on every file system
# ---------------------------------------------------------------------------


def test_existing_variant_matches_case_and_yaml_extension(tmp_path: Path):
    _write(tmp_path, {".github/workflows/CI.yml": "x", ".github/dependabot.yaml": "x", "k8s/Deployment.YAML": "x"})
    assert existing_variant(tmp_path, ".github/workflows/ci.yml") == ".github/workflows/CI.yml"
    assert existing_variant(tmp_path, ".github/dependabot.yml") == ".github/dependabot.yaml"
    assert existing_variant(tmp_path, "k8s/deployment.yaml") == "k8s/Deployment.YAML"
    assert existing_variant(tmp_path, "k8s/service.yaml") == "k8s/service.yaml"
    assert existing_variant(tmp_path, "missing/dir/file.yml") == "missing/dir/file.yml"


def test_existing_variant_prefers_the_exact_name_then_the_same_extension(tmp_path: Path):
    _write(tmp_path, {"two/CI.yaml": "x", "two/Ci.yml": "x", "dir/ci.yml/placeholder": "x"})
    assert existing_variant(tmp_path, "two/ci.yml") == "two/Ci.yml"
    assert existing_variant(tmp_path, "dir/CI.yml") == "dir/CI.yml"  # a directory isn't a match
    if _case_sensitive(tmp_path):
        _write(tmp_path, {"wf/ci.yml": "x", "wf/CI.yml": "x"})
        assert existing_variant(tmp_path, "wf/ci.yml") == "wf/ci.yml"


def _case_sensitive(root: Path) -> bool:
    probe = root / "CaseProbe"
    probe.write_text("", encoding="utf-8")
    try:
        return not (root / "caseprobe").exists()
    finally:
        probe.unlink()


def test_generate_merges_into_an_existing_upper_case_workflow(tmp_path: Path):
    repo = _write(
        tmp_path / "repo",
        {
            **PYTHON_REPO,
            ".github/workflows/CI.yml": (
                "name: CI\non: [push]\njobs:\n  docs:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make docs\n"
            ),
        },
    )
    out = _generate(repo)
    assert sorted(os.listdir(repo / ".github" / "workflows")) == ["CI.yml"]
    doc = YAML(typ="safe").load((repo / ".github/workflows/CI.yml").read_text(encoding="utf-8"))
    assert set(doc["jobs"]) == {"docs", "test"}
    assert "CI.yml" in out

    res = runner.invoke(app, ["check", "--path", str(repo)])
    assert res.exit_code == 0, res.stdout
    assert "does not exist" not in res.stdout


def test_generate_merges_into_an_existing_yaml_extension_workflow(tmp_path: Path):
    repo = _write(
        tmp_path / "repo",
        {
            **PYTHON_REPO,
            ".github/workflows/ci.yaml": (
                "name: CI\non: [push]\njobs:\n  docs:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make docs\n"
            ),
        },
    )
    _generate(repo)
    assert sorted(os.listdir(repo / ".github" / "workflows")) == ["ci.yaml"]
    assert sorted(os.listdir(repo / ".github")) == ["dependabot.yml", "workflows"]


# ---------------------------------------------------------------------------
# B2: an existing `on:` block is kept as written
# ---------------------------------------------------------------------------

PNPM_MONOREPO = {
    "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n",
    "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
    "package.json": '{"name": "mono", "private": true}',
    "packages/core/package.json": '{"name": "core", "scripts": {"test": "vitest run"}}',
    "packages/core/index.ts": "export {}\n",
    "packages/web/package.json": '{"name": "web", "scripts": {"test": "vitest run"}}',
    "packages/web/index.ts": "export {}\n",
}

HONO_TRIGGERS = """name: ci
on:
  push:
    branches: [main, next]
    paths-ignore:
      - 'adapters/**'
  pull_request:
    branches: ['*']
    paths-ignore:
      - 'docs/**'
jobs:
  main:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
      - run: bun run test
"""


def _on(repo: Path, name: str = "ci.yml") -> dict:
    doc = YAML(typ="safe").load((repo / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    return doc["on"]


def test_paths_are_not_added_beside_paths_ignore(tmp_path: Path):
    repo = _write(tmp_path / "hono", {**PNPM_MONOREPO, ".github/workflows/ci.yml": HONO_TRIGGERS})
    _generate(repo)
    on = _on(repo)
    assert on["push"] == {"branches": ["main", "next"], "paths-ignore": ["adapters/**"]}
    assert on["pull_request"] == {"branches": ["*"], "paths-ignore": ["docs/**"]}


def test_existing_triggers_are_not_narrowed_to_the_detected_packages(tmp_path: Path):
    axum_triggers = "name: CI\non:\n  push:\n    branches:\n      - main\n  pull_request: {}\njobs:\n"
    axum_triggers += "  check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: cargo check --all\n"
    repo = _write(tmp_path / "axum", {**PNPM_MONOREPO, ".github/workflows/ci.yml": axum_triggers})
    _generate(repo)
    assert _on(repo) == {"push": {"branches": ["main"]}, "pull_request": {}}


def test_fresh_monorepo_workflow_filters_paths_but_never_with_a_catch_all(tmp_path: Path):
    repo = _write(tmp_path / "mono", PNPM_MONOREPO)
    _generate(repo)
    assert _on(repo)["push"]["paths"] == ["*", ".github/workflows/**", "packages/core/**", "packages/web/**"]

    hybrid = _write(tmp_path / "hybrid", {**PNPM_MONOREPO, **PYTHON_REPO})
    _generate(hybrid)
    assert "paths" not in _on(hybrid)["push"]
    assert "paths" not in _on(hybrid)["pull_request"]


def test_policy_paths_replace_paths_ignore_rather_than_sitting_beside_it(tmp_path: Path):
    repo = _write(
        tmp_path / "hono",
        {**PNPM_MONOREPO, ".github/workflows/ci.yml": HONO_TRIGGERS, ".heurix.toml": '[ci]\npaths = ["src/**"]\n'},
    )
    out = _generate(repo)
    on = _on(repo)
    for trigger in ("push", "pull_request"):
        assert on[trigger]["paths"] == ["src/**"]
        assert "paths-ignore" not in on[trigger]
    assert "on.push.paths-ignore" in out
