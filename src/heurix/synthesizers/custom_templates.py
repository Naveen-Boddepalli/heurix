"""
Jinja2 rendering for repositories with their own templates, installed with ``heurix[templates]``.

templating.py imports this module only when a repository has templates of its own. Every other
render goes through builtin_templates.py.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from jinja2 import ChoiceLoader, FileSystemLoader, PackageLoader, StrictUndefined
from jinja2.loaders import split_template_path
from jinja2.sandbox import ImmutableSandboxedEnvironment

from heurix.synthesizers.templating import (
    resolve_templates_dir,
    yaml_block,
    yaml_inline_list,
    yaml_scalar,
)


class SafeFileSystemLoader(FileSystemLoader):
    """FileSystemLoader enforcing strict repo_root containment even across symlinks (SEC-01)."""

    def __init__(
        self,
        searchpath: str | Path,
        repo_root: str | Path,
        encoding: str = "utf-8",
    ) -> None:
        self.repo_root_resolved = Path(repo_root).resolve()
        super().__init__(str(searchpath), encoding=encoding, followlinks=False)

    def get_source(self, environment: Any, template: str) -> tuple[str, str, Callable[[], bool]]:
        pieces = split_template_path(template)
        for searchpath in self.searchpath:
            candidate = Path(searchpath).joinpath(*pieces)
            if not candidate.resolve().is_relative_to(self.repo_root_resolved):
                raise ValueError(
                    f"Path traversal security violation: template '{template}' resolves outside repository root '{self.repo_root_resolved}'"
                )

        contents, filename, uptodate = super().get_source(environment, template)
        resolved = Path(filename).resolve()
        if not resolved.is_relative_to(self.repo_root_resolved):
            raise ValueError(
                f"Path traversal security violation: template '{template}' resolves outside repository root '{self.repo_root_resolved}'"
            )
        return contents, filename, uptodate


def create_template_environment(
    repo_root: str | Path | None = None,
    templates_dir: str | None = None,
) -> ImmutableSandboxedEnvironment:
    """
    Create a hardened ImmutableSandboxedEnvironment with ChoiceLoader.

    Repo-local templates (.heurix/templates/ or [engine].templates_dir) are checked first via
    SafeFileSystemLoader, falling back to bundled PackageLoader("heurix", "templates").
    """
    loaders: list[Any] = []
    local_dir = resolve_templates_dir(repo_root, templates_dir)
    if local_dir is not None and repo_root is not None:
        loaders.append(SafeFileSystemLoader(local_dir, repo_root=Path(repo_root).resolve()))
    loaders.append(PackageLoader("heurix", "templates"))
    env = ImmutableSandboxedEnvironment(
        loader=ChoiceLoader(loaders),
        autoescape=False,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    env.filters["yaml_scalar"] = yaml_scalar
    env.filters["yaml_block"] = yaml_block
    env.filters["yaml_inline_list"] = yaml_inline_list
    return env
