"""
Matching generated file paths to the files already in a repository.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

_YAML_SUFFIXES = (".yml", ".yaml")


def _variant_key(name: str) -> tuple[str, str]:
    stem, suffix = os.path.splitext(name)
    suffix = suffix.lower()
    return stem.lower(), ".yml" if suffix in _YAML_SUFFIXES else suffix


def existing_variant(repo_root: str | Path, rel_path: str) -> str:
    """
    The repository path of the existing file that the generated `rel_path` stands for.

    A target such as `.github/workflows/ci.yml` also matches an existing `CI.yml` or `ci.yaml`:
    names are compared ignoring case, with `.yml` and `.yaml` interchangeable. Heurix then merges
    into that file instead of writing a second workflow beside it. Case is ignored on every file
    system, so macOS and Linux treat the repository the same way. Returns `rel_path` itself when
    a file with exactly that name exists or nothing matches.
    """
    rel = PurePosixPath(rel_path)
    parent = Path(repo_root) / rel.parent
    try:
        names = os.listdir(parent)
    except OSError:
        return rel_path
    if rel.name in names:
        return rel_path
    wanted = _variant_key(rel.name)
    suffix = os.path.splitext(rel.name)[1]
    matches = [name for name in names if _variant_key(name) == wanted and (parent / name).is_file()]
    if not matches:
        return rel_path
    # Several variants: prefer the generated extension's spelling, then a stable order.
    best = min(matches, key=lambda name: (os.path.splitext(name)[1] != suffix, name))
    return str(rel.parent / best) if str(rel.parent) != "." else best
