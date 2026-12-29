"""
Merges that damaged existing workflows in real repositories: a hand-written `test` job taken over
(Express), `paths` added beside `paths-ignore` (Hono), untouched lists re-indented (ripgrep),
blank lines dropped (pydantic), output that changed from run to run (Datasette), `CI.yml`
handled differently on macOS and Linux (Axum), and untouched jobs rewritten in the file's main
layout: a second list indentation (ripgrep, redis), multi-line flow lists (LangGraph), `run :`
(Axum).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from ruamel.yaml import YAML

from cli_runner import CliRunner
from heurix.cli import app
from heurix.core.merger import SmartMerger
from heurix.core.paths import existing_variant
from heurix.detectors import analyze_repository, stable_repo_name

runner = CliRunner()
LANGUAGES = ("python", "node", "go", "rust", "cpp")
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
    ".heurix.toml": "[ci]\ninclude_k8s = true\n",
}


def test_root_dockerfile_comes_first_whatever_the_hash_seed(tmp_path: Path):
    # demos/ images aren't the app's, so use a second app image for the ordering check.
    repo = _write(tmp_path / "repo", {**DATASETTE_LIKE, "proxy/Dockerfile": "FROM httpd\nEXPOSE 80\n"})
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


# ---------------------------------------------------------------------------
# B1: only jobs Heurix generated are updated
# ---------------------------------------------------------------------------

NODE_REPO = {
    "package.json": '{"name": "express", "scripts": {"test": "mocha", "lint": "eslint ."}}',
    "package-lock.json": '{"lockfileVersion": 3}',
    "index.js": "module.exports = {}\n",
}

EXPRESS_CI = """name: ci

on:
  push:
    branches:
      - master
    paths-ignore:
      - '*.md'
  pull_request:

jobs:
  test:
    strategy:
      fail-fast: false
      matrix:
        os: [ubuntu-latest, windows-latest]
        node-version: [18, 19, 20]

    name: Node.js ${{ matrix.node-version }} - ${{matrix.os}}

    runs-on: ${{ matrix.os }}
    steps:
      - uses: actions/checkout@v4

      - name: Setup Node.js ${{ matrix.node-version }}
        uses: actions/setup-node@v4
        with:
          node-version: ${{ matrix.node-version }}

      - name: Install dependencies
        run: npm install

      - name: Run tests
        shell: bash
        run: npm run test-ci

  coverage:
    needs: test
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: echo coverage
"""


def _ci(repo: Path, name: str = "ci.yml") -> str:
    return (repo / ".github" / "workflows" / name).read_text(encoding="utf-8")


def _jobs(text: str) -> dict:
    return YAML(typ="safe").load(text)["jobs"]


def test_hand_written_test_job_is_left_alone(tmp_path: Path):
    repo = _write(tmp_path / "express", {**NODE_REPO, ".github/workflows/ci.yml": EXPRESS_CI})
    out = _generate(repo)
    merged = _ci(repo)

    # The original file is unchanged; Heurix's job is appended under its own ID.
    assert merged.startswith(EXPRESS_CI)
    jobs = _jobs(merged)
    assert list(jobs) == ["test", "coverage", "heurix-test"]
    assert jobs["coverage"]["needs"] == "test"
    assert any(s.get("name") == "Run tests (node)" for s in jobs["heurix-test"]["steps"])
    assert "jobs.test: Heurix didn't generate it" in out
    assert "jobs.heurix-test" in out

    _generate(repo)
    assert _ci(repo) == merged


def test_heurix_job_returns_to_its_id_when_the_hand_written_one_goes(tmp_path: Path):
    repo = _write(tmp_path / "express", {**NODE_REPO, ".github/workflows/ci.yml": EXPRESS_CI})
    _generate(repo)
    text = _ci(repo)
    start, end = text.index("  test:\n"), text.index("  coverage:\n")
    (repo / ".github/workflows/ci.yml").write_text(text[:start] + text[end:], encoding="utf-8")

    out = _generate(repo)
    jobs = _jobs(_ci(repo))
    assert "heurix-test" not in jobs
    assert any(s.get("name") == "Run tests (node)" for s in jobs["test"]["steps"])
    assert "jobs.heurix-test: renamed to jobs.test" in out


def test_preserved_hand_written_job_stands_in_for_heurix_job(tmp_path: Path):
    preserved = EXPRESS_CI.replace("jobs:\n  test:\n", "jobs:\n  # @heurix:preserve\n  test:\n")
    repo = _write(tmp_path / "express", {**NODE_REPO, ".github/workflows/ci.yml": preserved})
    out = _generate(repo)
    assert _ci(repo) == preserved
    assert "Heurix didn't generate it" not in out


def test_existing_heurix_style_jobs_are_still_updated(tmp_path: Path):
    """A job with Heurix's own steps is Heurix's, even in a file without the header comment."""
    existing = """name: CI
on: [push]
jobs:
  test:
    runs-on: ubuntu-22.04
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4
      - name: Install dependencies
        run: npm install
      - name: Run tests (node)
        run: npm run old-test
"""
    repo = _write(tmp_path / "app", {**NODE_REPO, ".github/workflows/ci.yml": existing})
    out = _generate(repo)
    jobs = _jobs(_ci(repo))
    assert list(jobs) == ["test"]
    assert jobs["test"]["runs-on"] == "ubuntu-latest"
    assert "jobs.test.runs-on: 'ubuntu-22.04' -> 'ubuntu-latest'" in out


def test_written_by_heurix_recognises_each_kind_of_generated_job():
    from heurix.core.merger import _written_by_heurix

    checkout = {"name": "Checkout repository", "uses": "actions/checkout@v7"}
    deploy = {"steps": [checkout, {"name": "Deploy to Vercel (Production)", "uses": "amondnet/vercel-action@v25"}]}
    install_only = {
        "steps": [
            checkout,
            {"name": "Set up Node.js 20", "uses": "actions/setup-node@v4"},
            {"name": "Install dependencies", "run": "npm ci"},
        ]
    }
    lint = {"steps": [checkout, {"name": "Lint code (python)", "run": "ruff check ."}]}
    bare = {"steps": [checkout]}
    hand_written = {"steps": [{"uses": "actions/checkout@v4"}, {"name": "Run tests", "run": "npm test"}]}
    renamed_checkout = {"steps": [{"name": "Checkout", "uses": "actions/checkout@v4"}, lint["steps"][1]]}

    for job in (deploy, install_only, lint):
        assert _written_by_heurix(job, {"steps": []}, heurix_workflow=False)
    # Only steps the generated job also has: Heurix's job from before it had anything to run.
    assert _written_by_heurix(bare, {"steps": [checkout, lint["steps"][1]]}, heurix_workflow=False)
    assert not _written_by_heurix({"steps": [checkout, {"run": "make"}]}, {"steps": [checkout]}, heurix_workflow=False)
    assert not _written_by_heurix(hand_written, {"steps": []}, heurix_workflow=False)
    assert not _written_by_heurix(renamed_checkout, {"steps": []}, heurix_workflow=False)
    assert _written_by_heurix(hand_written, {"steps": []}, heurix_workflow=True)


def test_hand_written_job_with_a_parenthesised_test_step_is_kept(tmp_path: Path):
    # nodejs/undici: the job was deleted, along with another job's `needs` entry for it.
    workflow = """name: CI
on: [push, pull_request]
jobs:
  test-without-intl:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout Repository
        uses: actions/checkout@v7
      - name: Run tests (excluding WPT)
        run: npm run test:without-intl
  test-release:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout Repository
        uses: actions/checkout@v7
      - name: Build (release)
        run: npm run build
  automerge:
    needs:
      - test-without-intl
      - test-release
    runs-on: ubuntu-latest
    steps:
      - run: echo merge
"""
    repo = _write(
        tmp_path,
        {"package.json": '{"scripts": {"test": "jest"}}', ".github/workflows/ci.yml": workflow},
    )
    before = YAML(typ="safe").load(workflow)["jobs"]
    _generate(repo)
    jobs = YAML(typ="safe").load((repo / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    assert {name: jobs.get(name) for name in before} == before
    assert "test" in jobs


def test_generated_step_names_are_recognised_for_every_language_and_runner():
    from heurix.core.merger import _generated_test_keys

    names = [f"{kind} ({lang})" for kind in ("Run tests", "Lint code", "Build") for lang in LANGUAGES]
    names += ["Run E2E tests (playwright)", "Run E2E tests (cypress)"]
    for name in names:
        assert _generated_test_keys({"steps": [{"name": name, "run": "x"}]}) == {name.lower()}
    for name in ("Run tests (excluding WPT)", "Run E2E tests (chrome)", "Build (release)", "Lint code (all)"):
        assert not _generated_test_keys({"steps": [{"name": name, "run": "x"}]})


HEADER = "# Synthesized deterministically by Heurix (hx)\n"


def _merge(existing: str, new: str) -> tuple[dict, SmartMerger, str]:
    merger = SmartMerger()
    text = merger.merge_yaml(existing, new)
    return YAML(typ="safe").load(text), merger, text


def test_user_matrix_axes_and_matrix_references_survive_regeneration():
    existing = (
        HEADER
        + """name: CI
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      max-parallel: 2
      matrix:
        python-version: ['3.11', '3.12']
        arch: [x64, arm64]
        include:
          - arch: arm64
            experimental: true
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Set up Python ${{ matrix.python-version }}
        uses: actions/setup-python@v6
        with:
          python-version: ${{ matrix.python-version }}
          architecture: ${{ matrix.arch }}
      - name: Run tests (python)
        run: python -m pytest
        continue-on-error: ${{ matrix.experimental == true }}
"""
    )
    new = (
        HEADER
        + """name: CI
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        python-version: ['3.12', '3.13']
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Set up Python ${{ matrix.python-version }}
        uses: actions/setup-python@v6
        with:
          python-version: ${{ matrix.python-version }}
      - name: Run tests (python)
        run: python -m pytest
"""
    )
    doc, merger, _ = _merge(existing, new)
    job = doc["jobs"]["test"]
    assert job["strategy"] == {
        "fail-fast": False,
        "max-parallel": 2,
        "matrix": {
            "python-version": ["3.12", "3.13"],
            "arch": ["x64", "arm64"],
            "include": [{"arch": "arm64", "experimental": True}],
        },
    }
    setup = job["steps"][1]
    assert setup["with"] == {"python-version": "${{ matrix.python-version }}", "architecture": "${{ matrix.arch }}"}
    assert job["steps"][2]["continue-on-error"] == "${{ matrix.experimental == true }}"
    assert merger.replaced == ['jobs.test.strategy.matrix.python-version: \'["3.11", "3.12"]\' -> \'["3.12", "3.13"]\'']


def test_runs_on_from_a_user_matrix_axis_is_kept():
    existing = (
        HEADER
        + """jobs:
  test:
    runs-on: ${{ matrix.platform }}
    strategy:
      matrix:
        platform: [ubuntu-latest, windows-latest]
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Run tests (node)
        run: npm test
"""
    )
    new = (
        HEADER
        + """jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Run tests (node)
        run: npm test
"""
    )
    doc, merger, _ = _merge(existing, new)
    job = doc["jobs"]["test"]
    assert job["runs-on"] == "${{ matrix.platform }}"
    assert job["strategy"] == {"matrix": {"platform": ["ubuntu-latest", "windows-latest"]}}
    assert merger.replaced == []


def test_heurix_matrix_is_removed_when_no_longer_generated_and_its_references_go_with_it():
    existing = (
        HEADER
        + """jobs:
  test:
    runs-on: ${{ matrix.os }}
    strategy:
      fail-fast: false
      matrix:
        os: [ubuntu-latest, macos-latest]
        python-version: ['3.11', '3.12']
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Set up Python ${{ matrix.python-version }}
        uses: actions/setup-python@v6
        with:
          python-version: ${{ matrix.python-version }}
      - name: Run tests (python)
        run: python -m pytest
"""
    )
    new = (
        HEADER
        + """jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Set up Python 3.12
        uses: actions/setup-python@v6
        with:
          python-version: '3.12'
      - name: Run tests (python)
        run: python -m pytest
"""
    )
    doc, merger, text = _merge(existing, new)
    job = doc["jobs"]["test"]
    assert "strategy" not in job
    assert "matrix." not in text
    assert job["runs-on"] == "ubuntu-latest"
    assert any(note.startswith("jobs.test.strategy: removed") for note in merger.replaced)
    assert "jobs.test.runs-on: '${{ matrix.os }}' -> 'ubuntu-latest'" in merger.replaced


def test_user_keys_on_a_generated_step_are_kept_and_every_dropped_value_is_listed():
    existing = (
        HEADER
        + """jobs:
  test:
    runs-on: ubuntu-latest
    services:
      redis:
        image: redis:7
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Set up Node.js 20
        uses: actions/setup-node@v4
        with:
          node-version: 20
          cache: npm
      - name: Run tests (node)
        id: tests
        if: github.event_name == 'push'
        run: npm test
        env:
          DATABASE_URL: postgres://localhost/test
          CI: 'true'
        timeout-minutes: 10
"""
    )
    new = (
        HEADER
        + """jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Set up Node.js 22
        uses: actions/setup-node@v4
        with:
          node-version: '22'
      - name: Run tests (node)
        run: npm run test:ci
        env:
          CI: '1'
"""
    )
    doc, merger, _ = _merge(existing, new)
    run = doc["jobs"]["test"]["steps"][2]
    assert run == {
        "name": "Run tests (node)",
        "id": "tests",
        "if": "github.event_name == 'push'",
        "run": "npm run test:ci",
        "env": {"CI": "1", "DATABASE_URL": "postgres://localhost/test"},
        "timeout-minutes": 10,
    }
    assert "cache" not in doc["jobs"]["test"]["steps"][1]["with"]
    assert sorted(merger.replaced) == sorted(
        [
            'jobs.test.services: removed (\'{"redis": {"image": "redis:7"}}\')',
            "jobs.test.steps['Set up Node.js 22'].with.node-version: '20' -> '22'",
            "jobs.test.steps['Set up Node.js 22'].with.cache: removed ('npm')",
            "jobs.test.steps['Run tests (node)'].run: 'npm test' -> 'npm run test:ci'",
            "jobs.test.steps['Run tests (node)'].env.CI: 'true' -> '1'",
        ]
    )


def test_needs_and_working_directory_changes_are_listed():
    existing = (
        HEADER
        + """jobs:
  test-web:
    needs: lint
    runs-on: ubuntu-latest
    defaults:
      run:
        working-directory: apps/old
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Run tests (node)
        run: npm test
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: echo lint
"""
    )
    new = (
        HEADER
        + """jobs:
  test-web:
    needs: changes
    runs-on: ubuntu-latest
    defaults:
      run:
        working-directory: apps/web
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Run tests (node)
        run: npm test
"""
    )
    doc, merger, _ = _merge(existing, new)
    assert doc["jobs"]["test-web"]["defaults"]["run"]["working-directory"] == "apps/web"
    assert merger.replaced == [
        "jobs.test-web.defaults.run.working-directory: 'apps/old' -> 'apps/web'",
        "jobs.test-web.needs: 'lint' -> 'changes'",
    ]


def test_generated_jobs_needing_a_renamed_job_follow_it():
    existing = """jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: make test
"""
    new = """jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Run tests (node)
        run: npm test
  deploy_vercel:
    needs: test
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Deploy to Vercel (Production)
        uses: amondnet/vercel-action@v25
"""
    doc, merger, _ = _merge(existing, new)
    assert list(doc["jobs"]) == ["test", "heurix-test", "deploy_vercel"]
    assert doc["jobs"]["test"] == {"runs-on": "ubuntu-latest", "steps": [{"run": "make test"}]}
    assert doc["jobs"]["deploy_vercel"]["needs"] == "heurix-test"
    assert merger.kept == [
        "jobs.test: Heurix didn't generate it, so it is left alone; Heurix's job is added as jobs.heurix-test"
    ]


# ---------------------------------------------------------------------------
# B3: untouched parts of the file keep their layout, byte for byte
# ---------------------------------------------------------------------------


def test_detect_layout():
    from heurix.core.merger import _detect_layout

    heurix_style = "on:\n  push:\n    branches:\n      - main\njobs:\n  a:\n    steps:\n      - run: x\n"
    assert _detect_layout(heurix_style) == (2, 4, 2, False)
    flush = "---\non:\n  push:\n    branches:\n    - main\njobs:\n  a:\n    steps:\n    - run: x\n"
    assert _detect_layout(flush) == (2, 2, 0, True)
    wide = "jobs:\n    a:\n        steps:\n            -   run: x\n            -   run: y\n"
    assert _detect_layout(wide) == (4, 8, 4, False)
    # Lines inside a block scalar that look like keys don't count.
    script = "jobs:\n  a:\n    steps:\n      - run: |\n          case $x in\n          a:\n          - b\n"
    assert _detect_layout(script) == (2, 4, 2, False)
    assert _detect_layout("") == (2, 4, 2, False)


RIPGREP_STYLE = """---
name: ci
on:
  pull_request:
  push:
    branches:
    - master
  schedule:
  - cron: '00 01 * * *'

# Drop write-all permissions on `schedule`.
permissions:
  # to fetch code (actions/checkout)
  contents: read

jobs:
  rustfmt:
    runs-on: ubuntu-latest
    steps:
    - name: Checkout repository
      uses: actions/checkout@v4

    - name: Check formatting
      run: cargo fmt --all --check

  # Docs must build without warnings.
  docs: # keep this job
    runs-on: ubuntu-latest
    steps:
    - uses: actions/checkout@v4
    # build the docs
    - run: cargo doc --no-deps

  # The pinned build.
  test:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        include:
        - build: pinned
          os: ubuntu-latest
    steps:
    - uses: actions/checkout@v4
    - run: cargo test
"""

RUST_REPO = {
    "Cargo.toml": '[package]\nname = "rg"\nversion = "0.1.0"\nedition = "2021"\n',
    "Cargo.lock": "version = 3\n",
    "src/main.rs": "fn main() {}\n",
}


def test_merge_keeps_the_files_own_layout_comments_and_blank_lines(tmp_path: Path):
    repo = _write(tmp_path / "ripgrep", {**RUST_REPO, ".github/workflows/ci.yml": RIPGREP_STYLE})
    _generate(repo)
    merged = _ci(repo)
    assert merged.startswith(RIPGREP_STYLE)
    added = merged[len(RIPGREP_STYLE) :]
    assert added.startswith("  heurix-test:\n")
    assert "\n    steps:\n    - name: Checkout repository\n" in added

    _generate(repo)
    assert _ci(repo) == merged


def test_comments_and_blank_lines_around_updated_jobs_and_steps_are_kept():
    existing = (
        HEADER
        + """name: CI
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: make lint

  # The generated test job, with a note.
  test: # runs on every push
    runs-on: ubuntu-22.04
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7

      # Run the suite.
      - name: Run tests (node)
        run: npm test

  # Deploys after the tests.
  deploy:
    needs: test
    runs-on: ubuntu-latest
    steps:
      - run: make deploy
"""
    )
    new = (
        HEADER
        + """name: CI
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Run tests (node)
        run: npm test
"""
    )
    merger = SmartMerger()
    merged = merger.merge_yaml(existing, new)
    assert merged == existing.replace("runs-on: ubuntu-22.04", "runs-on: ubuntu-latest")
    assert merger.merge_yaml(merged, new) == merged


def test_check_applies_job_policy_to_heurix_job_not_the_hand_written_one(tmp_path: Path):
    policy = '[ci.runners]\ntest = "ubuntu-24.04"\n\n[[ci.steps.pre_test]]\nname = "Warm cache"\nrun = "echo warm"\n'
    repo = _write(
        tmp_path / "express",
        {**NODE_REPO, ".github/workflows/ci.yml": EXPRESS_CI, ".heurix.toml": policy},
    )
    _generate(repo)
    jobs = _jobs(_ci(repo))
    assert jobs["heurix-test"]["runs-on"] == "ubuntu-24.04"
    assert any(s.get("name") == "Warm cache" for s in jobs["heurix-test"]["steps"])
    assert not any(s.get("name") == "Warm cache" for s in jobs["test"]["steps"])

    res = runner.invoke(app, ["check", "--path", str(repo)])
    assert res.exit_code == 0, res.stdout
    assert "Zero Drift Detected" in res.stdout


def test_expression_matrix_is_kept_and_changed_strategy_keys_are_listed():
    job = """jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
{strategy}
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Run tests (node)
        run: npm test
"""
    generated = "      fail-fast: false\n      matrix:\n        node-version: ['20', '22']"
    dynamic = "      matrix: ${{ fromJSON(needs.plan.outputs.matrix) }}"
    doc, merger, _ = _merge(HEADER + job.format(strategy=dynamic), HEADER + job.format(strategy=generated))
    assert doc["jobs"]["test"]["strategy"] == {"matrix": "${{ fromJSON(needs.plan.outputs.matrix) }}"}
    assert merger.replaced == []

    fail_fast = "      fail-fast: true\n      matrix:\n        node-version: ['20', '22']"
    doc, merger, _ = _merge(HEADER + job.format(strategy=fail_fast), HEADER + job.format(strategy=generated))
    assert doc["jobs"]["test"]["strategy"]["fail-fast"] is False
    assert merger.replaced == ["jobs.test.strategy.fail-fast: 'true' -> 'false'"]


# ---------------------------------------------------------------------------
# E1-E3: jobs and keys the merge doesn't change keep their text byte for byte
# ---------------------------------------------------------------------------

# Most jobs put `- ` flush with `steps:`; `docs` (ripgrep) and `sanitizer` (redis) indent it.
RIPGREP_MIXED = """name: ci
on:
  pull_request:
  push:
    branches:
    - master
jobs:
  rustfmt:
    runs-on: ubuntu-latest
    steps:
    - uses: actions/checkout@v4
    - run: cargo fmt --all --check

  docs:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4
      - name: Check documentation
        env:
          RUSTDOCFLAGS: -D warnings
        run: cargo doc --no-deps

  sanitizer:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: make
        # build with TLS module just for compilation coverage
        run: make SANITIZER=address
      - name: Fix up Cargo.lock
        run : cargo +nightly update -p version_check@0.1.0 --precise 0.1.4

  clippy:
    runs-on: ubuntu-latest
    steps:
    - uses: actions/checkout@v4
    - run: cargo clippy
"""


def test_untouched_jobs_keep_their_own_indentation_and_spacing(tmp_path: Path):
    # E1 (ripgrep, redis) and E3 (axum: `run :`): only the added job follows the file's layout.
    repo = _write(tmp_path / "ripgrep", {**RUST_REPO, ".github/workflows/ci.yml": RIPGREP_MIXED})
    _generate(repo)
    merged = _ci(repo)
    assert merged.startswith(RIPGREP_MIXED)
    added = merged[len(RIPGREP_MIXED) :]
    assert added.startswith("  test:\n")
    assert "\n    steps:\n    - name: Checkout repository\n" in added

    _generate(repo)
    assert _ci(repo) == merged


LANGGRAPH_STYLE = """name: CI

on:
  push:
    branches:
      - main
  pull_request:
  \n
permissions:
  contents: read

jobs:
  lint:
    name: cd ${{ matrix.working-directory }}
    strategy:
      matrix:
        working-directory:
          [
            "libs/langgraph",
            "libs/sdk-py",
          ]
    uses: ./.github/workflows/_lint.yml
    with:
      working-directory: ${{ matrix.working-directory }}

  ci_success:
    name: "CI Success"
    needs:
      [
        lint,
      ]
    if: |
      always()
    runs-on: ubuntu-latest
    steps:
      - run: echo done
"""


def test_multi_line_flow_lists_and_whitespace_only_lines_are_kept(tmp_path: Path):
    # E2 (langgraph): prettier-style flow lists and a line holding only spaces stay as written.
    repo = _write(tmp_path / "langgraph", {**PYTHON_REPO, ".github/workflows/ci.yml": LANGGRAPH_STYLE})
    _generate(repo)
    merged = _ci(repo)
    assert merged.startswith(LANGGRAPH_STYLE)
    assert merged[len(LANGGRAPH_STYLE) :].startswith("  test:\n")

    _generate(repo)
    assert _ci(repo) == merged


def test_changed_job_keeps_the_text_of_its_unchanged_keys():
    # Inside a job the merge updates, keys it leaves alone keep their text too.
    existing = (
        HEADER
        + """name: CI
jobs:
  test:
    runs-on: ubuntu-22.04
    strategy:
      matrix:
        node-version:
          [
            "20",
            "22",
          ]
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Run tests (node)
        run: npm test
"""
    )
    new = existing.replace("ubuntu-22.04", "ubuntu-latest").replace(
        '\n          [\n            "20",\n            "22",\n          ]', " ['20', '22']"
    )
    merged = SmartMerger().merge_yaml(existing, new)
    assert merged == existing.replace("ubuntu-22.04", "ubuntu-latest")


def test_comments_before_a_removed_job_are_not_brought_back():
    # The splice takes the blank and comment lines after a key only when the merge kept them.
    from heurix.core.merger import _collect_splices

    yaml = YAML()
    original = "a: 1\n\n# about b\nb: 2\n"
    dumped = "a: 1\nc: 3\n"
    splices: list[tuple[int, int, int, int]] = []
    o_lines, d_lines = original.split("\n"), dumped.split("\n")
    _collect_splices(yaml.load(original), yaml.load(dumped), o_lines, d_lines, len(o_lines), len(d_lines), splices)
    assert splices == [(0, 1, 0, 1)]
