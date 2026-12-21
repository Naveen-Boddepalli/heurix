"""
Maintenance and Hygiene Workflow Synthesizer (Dependabot).
"""

from __future__ import annotations

import posixpath
from typing import Any

from heurix.core.context import ProjectContext
from heurix.core.policy import HeurixPolicy
from heurix.synthesizers.base import BaseSynthesizer
from heurix.synthesizers.templating import render_yaml_template

ECOSYSTEM_MAP: dict[str, str] = {
    "python": "pip",
    "node": "npm",
    "rust": "cargo",
    "go": "gomod",
}


def _normalize_dir(path: str) -> str:
    """Normalize a relative package or directory path to '/' or '/<subpath>'."""
    cleaned = (path or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned or cleaned == ".":
        return "/"
    return f"/{cleaned}"


def _package_update_dir(path: str, lockfile: str | None, *, in_root_job: bool = False) -> str:
    """
    Directory Dependabot should watch for a workspace package.

    A package that shares a lockfile in a parent directory (a pnpm, npm, Cargo or
    uv workspace) is updated from the lockfile's directory, where Dependabot
    updates the whole workspace at once; one entry per member would open the
    same pull request for each.
    """
    if in_root_job:
        return "/"
    directory = _normalize_dir(path)
    if lockfile:
        lock_dir = _normalize_dir(posixpath.dirname(lockfile.replace("\\", "/")))
        if lock_dir != directory and (lock_dir == "/" or directory.startswith(f"{lock_dir}/")):
            return lock_dir
    return directory


class MaintenanceSynthesizer(BaseSynthesizer):
    @property
    def name(self) -> str:
        return "Dependabot & Maintenance"

    def synthesize(self, context: ProjectContext) -> dict[str, str]:
        policy = HeurixPolicy.from_raw(context.policy_config)

        seen_pairs: set[tuple[str, str]] = {("github-actions", "/")}
        updates: list[dict[str, Any]] = [
            {
                "package-ecosystem": "github-actions",
                "directory": "/",
                "schedule": {"interval": "weekly"},
                "open-pull-requests-limit": 10,
            }
        ]

        pkg_entries: list[tuple[str, str, int]] = []
        subpkg_langs: set[str] = set()

        sorted_packages = sorted(
            context.monorepo_packages,
            key=lambda p: (_normalize_dir(p.path), p.language.lower()),
        )
        for pkg in sorted_packages:
            lang_key = pkg.language.lower()
            eco = ECOSYSTEM_MAP.get(lang_key)
            if not eco:
                continue
            directory = _package_update_dir(pkg.path, pkg.cache_dependency_path, in_root_job=pkg.in_root_job)
            if directory != "/":
                subpkg_langs.add(lang_key)
            pair = (eco, directory)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            limit = 10 if directory == "/" else 5
            pkg_entries.append((eco, directory, limit))

        for lang in context.languages:
            lang_key = lang.language.lower()
            eco = ECOSYSTEM_MAP.get(lang_key)
            if not eco or lang.package_manager == "none":
                continue
            directory = _normalize_dir(lang.working_dir)
            if lang.is_workspace_root is True and context.monorepo_packages:
                continue
            if lang.is_workspace_root is None and directory == "/" and lang_key in subpkg_langs:
                continue
            pair = (eco, directory)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            limit = 10 if directory == "/" else 5
            pkg_entries.append((eco, directory, limit))

        pkg_entries.sort(key=lambda item: (0 if item[1] == "/" else 1, item[1], item[0]))

        docker_entries: list[tuple[str, str, int]] = []
        for container in context.containers:
            raw_df = (container.dockerfile_path or "").strip().replace("\\", "/")
            while raw_df.startswith("./"):
                raw_df = raw_df[2:]
            parent_dir = posixpath.dirname(raw_df)
            directory = _normalize_dir(parent_dir)
            pair = ("docker", directory)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            docker_entries.append(("docker", directory, 10))

        docker_entries.sort(key=lambda item: (0 if item[1] == "/" else 1, item[1]))

        for eco, directory, limit in (*pkg_entries, *docker_entries):
            updates.append(
                {
                    "package-ecosystem": eco,
                    "directory": directory,
                    "schedule": {"interval": "weekly"},
                    "open-pull-requests-limit": limit,
                }
            )

        rendered = render_yaml_template(
            "dependabot/dependabot.yml.j2",
            {"updates": updates},
            repo_root=context.repo_root or None,
            templates_dir=policy.engine.templates_dir,
        )
        return {".github/dependabot.yml": rendered}
