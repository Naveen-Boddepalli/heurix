"""
Synthesizers module for Heurix.
"""

from __future__ import annotations

from heurix.core.context import ProjectContext
from heurix.core.paths import existing_variant
from heurix.core.policy import HeurixPolicy
from heurix.core.yamlstyle import prefer_double_quotes
from heurix.synthesizers.base import BaseSynthesizer
from heurix.synthesizers.github_actions import GitHubActionsSynthesizer
from heurix.synthesizers.kubernetes import KubernetesSynthesizer
from heurix.synthesizers.maintenance import MaintenanceSynthesizer

CI_WORKFLOW = ".github/workflows/ci.yml"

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
    `[ci] workflow` names the CI workflow file instead of `ci.yml`, and a repository that
    uses Renovate gets no `dependabot.yml`.
    """
    workflow_name = HeurixPolicy.from_raw(context.policy_config).ci.workflow
    results: dict[str, str] = {}
    for syn in DEFAULT_SYNTHESIZERS:
        if isinstance(syn, KubernetesSynthesizer) and not include_k8s:
            continue
        if isinstance(syn, MaintenanceSynthesizer) and (not include_dependabot or context.renovate_config):
            continue
        files = syn.synthesize(context)
        if workflow_name and CI_WORKFLOW in files:
            files[f".github/workflows/{workflow_name}"] = files.pop(CI_WORKFLOW)
        results.update(files)
    if context.yaml_double_quotes:
        results = {path: prefer_double_quotes(content) for path, content in results.items()}
    if context.repo_root:
        results = {existing_variant(context.repo_root, path): content for path, content in results.items()}
    return results
