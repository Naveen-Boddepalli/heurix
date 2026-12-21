"""Recognize existing GitHub Actions coverage of a standalone Node test suite."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from heurix.core.context import ProjectContext
from heurix.core.indexer import RepoIndexer
from heurix.core.merger import _is_heurix_workflow
from heurix.core.paths import existing_variant

# Match the entire script. A mention inside echo, a conditional, a filtered run or
# a failure swallowed by "|| true" doesn't establish that the suite gates the job.
_NODE_GATE = re.compile(r"(?:node[ \t]+--check[ \t]+[\w./-]+[ \t]*(?:&&|\n)\s*)*node[ \t]+--test")


def _run_defaults(scope: dict[str, Any]) -> dict[str, Any] | None:
    defaults = scope.get("defaults", {})
    run = defaults.get("run", {}) if isinstance(defaults, dict) else None
    return run if isinstance(run, dict) else None


def _runs_suite(job: Any, workflow_defaults: dict[str, Any]) -> bool:
    if not isinstance(job, dict) or not job.get("runs-on") or not isinstance(job.get("steps"), list):
        return False
    if "if" in job or "needs" in job or job.get("continue-on-error"):
        return False
    job_defaults = _run_defaults(job)
    if job_defaults is None:
        return False
    # GitHub overrides each key independently at workflow, job and step scope.
    defaults = workflow_defaults | job_defaults

    checked_out = False
    for step in job["steps"]:
        if not isinstance(step, dict):
            return False
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            options = step.get("with", {})
            checked_out = (
                "if" not in step
                and not step.get("continue-on-error")
                and isinstance(options, dict)
                and not {"path", "repository", "ref", "sparse-checkout"}.intersection(options)
            )
        run = step.get("run")
        if (
            checked_out
            and isinstance(run, str)
            and "if" not in step
            and not step.get("continue-on-error")
            and step.get("working-directory", defaults.get("working-directory", ".")) in (".", "./")
            and step.get("shell", defaults.get("shell", "bash")) in ("bash", "sh")
            and _NODE_GATE.fullmatch(run.strip())
        ):
            return True
    return False


def has_node_test_job(doc: Any) -> bool:
    """Check the job independently of branch filters on generated workflows."""
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
        return False
    defaults = _run_defaults(doc)
    return defaults is not None and any(_runs_suite(job, defaults) for job in doc["jobs"].values())


def _covers_both_events(doc: Any) -> bool:
    if not has_node_test_job(doc):
        return False
    events = doc.get("on")
    if isinstance(events, list):
        events = {event: None for event in events if isinstance(event, str)}
    return isinstance(events, dict) and all(events.get(key, False) in (None, {}) for key in ("push", "pull_request"))


def existing_node_ci(indexer: RepoIndexer, context: ProjectContext) -> str | None:
    """Defer only when the standalone suite is the entire requested CI job."""
    node = context.get_language("node")
    if (
        not node
        or node.package_manager != "none"
        or node.test_cmd != "node --test"
        or node.version_source != "default"
        or len(context.languages) != 1
        or context.containers
        or context.deployment_targets
        or context.services
        or context.policy_config
    ):
        return None

    # Keep managing an existing CI target even when another workflow also runs tests.
    target = existing_variant(indexer.root, ".github/workflows/ci.yml")
    candidates = [target] if indexer.has_file(target) else indexer.files
    for path in candidates:
        if not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path):
            continue
        if (Path(indexer.root) / path).is_symlink():
            continue
        text = indexer.read_text(path)
        if not text or "--test" not in text or _is_heurix_workflow(text):
            continue
        try:
            doc = YAML(typ="safe").load(text)
        except Exception:
            continue
        if _covers_both_events(doc):
            return path
    return None
