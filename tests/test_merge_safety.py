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

from heurix.detectors import analyze_repository, stable_repo_name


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
