"""
Synthesizers module for Heurix.
"""

from __future__ import annotations

from heurix.core.context import ProjectContext
from heurix.core.paths import existing_variant
from heurix.synthesizers.base import BaseSynthesizer
from heurix.synthesizers.github_actions import GitHubActionsSynthesizer
from heurix.synthesizers.kubernetes import KubernetesSynthesizer
from heurix.synthesizers.maintenance import MaintenanceSynthesizer

DEFAULT_SYNTHESIZERS: list[BaseSynthesizer] = [
    GitHubActionsSynthesizer(),
    MaintenanceSynthesizer(),
    KubernetesSynthesizer(),
]


def synthesize_all(
    context: ProjectContext,
    include_k8s: bool = True,
    include_dependabot: bool = True,
) -> dict[str, str]:
    """
    Runs all synthesizers against the project context.
    Returns mapping of { relative_path: yaml_content }.

    A path whose file already exists in the repository under another case or YAML extension
    (`CI.yml` for `ci.yml`, `dependabot.yaml`) is returned as that existing file's path.
    """
    results: dict[str, str] = {}
    for syn in DEFAULT_SYNTHESIZERS:
        if isinstance(syn, KubernetesSynthesizer) and not include_k8s:
            continue
        if isinstance(syn, MaintenanceSynthesizer) and not include_dependabot:
            continue
        files = syn.synthesize(context)
        results.update(files)
    if context.repo_root:
        results = {existing_variant(context.repo_root, path): content for path, content in results.items()}
    return results
