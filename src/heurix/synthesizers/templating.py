"""
YAML formatting helpers and template rendering for Heurix.

Bundled templates render in plain Python (builtin_templates.py). Repositories with their own
templates render through sandboxed Jinja2 (custom_templates.py), an optional dependency.
"""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from heurix.core.model import Model


class TemplateError(Exception):
    """A repository's own template can't be rendered."""


def _make_yaml() -> YAML:
    """Create a configured round-trip ruamel.yaml YAML instance."""
    y = YAML()
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    y.width = 4096
    return y


def _to_plain_data(obj: Any) -> Any:
    """Recursively convert models and nested structures into plain Python primitives."""
    if isinstance(obj, Model):
        return obj.model_dump(by_alias=True, exclude_none=True)
    if isinstance(obj, dict):
        return {k: _to_plain_data(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_plain_data(v) for v in obj]
    return obj


def yaml_scalar(val: Any) -> str:
    """Format a scalar for YAML 1.2 without losing '3.10', '1.20', 'true', or '${{ ... }}'."""
    if val is None:
        return "null"
    y = _make_yaml()
    buf = io.StringIO()
    y.dump(_to_plain_data(val), buf)
    out = buf.getvalue().rstrip("\n")
    if out.endswith("\n..."):
        out = out[:-4]
    elif out == "...":
        out = "''"
    return out


def yaml_block(obj: Any, indent: int = 0) -> str:
    """Dump a mapping or sequence via ruamel.yaml and indent every non-empty line."""
    if obj is None:
        return ""
    y = _make_yaml()
    buf = io.StringIO()
    y.dump(_to_plain_data(obj), buf)
    pad = " " * indent
    return "\n".join((pad + ln if ln else "") for ln in buf.getvalue().rstrip("\n").splitlines())


def yaml_inline_list(seq: Sequence[Any]) -> str:
    """Render an inline YAML sequence with each item formatted via yaml_scalar."""
    plain_seq = _to_plain_data(list(seq))
    return "[" + ", ".join(yaml_scalar(item) for item in plain_seq) + "]"


def normalize_yaml(rendered: str) -> str:
    """Round-trip rendered YAML through ruamel.yaml preserving comments and quotes."""
    if not rendered or not rendered.strip():
        return rendered
    y = _make_yaml()
    docs = [d for d in y.load_all(rendered) if d is not None]
    if not docs:
        return rendered
    buf = io.StringIO()
    if len(docs) == 1:
        y.dump(docs[0], buf)
    else:
        y.dump_all(docs, buf)
    return buf.getvalue()


def resolve_templates_dir(repo_root: str | Path | None = None, templates_dir: str | None = None) -> Path | None:
    """
    The repository's own template directory (.heurix/templates/ or [engine].templates_dir), or None
    when it doesn't exist. Raises ValueError when it resolves outside repo_root (SEC-01).
    """
    explicit_dir = templates_dir.strip() if isinstance(templates_dir, str) and templates_dir.strip() else None

    if repo_root is None or not str(repo_root).strip():
        if explicit_dir is not None:
            raise ValueError(
                f"Path traversal security violation: templates_dir '{explicit_dir}' cannot be resolved without repo_root"
            )
        return None

    root_resolved = Path(repo_root).resolve()
    rel_dir = explicit_dir if explicit_dir is not None else ".heurix/templates"
    resolved = (root_resolved / rel_dir).resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(
            f"Path traversal security violation: templates_dir '{rel_dir}' resolves outside repository root '{repo_root}'"
        )
    return resolved if resolved.is_dir() else None


def _render_custom(
    template_name: str,
    context: Mapping[str, Any],
    local_dir: Path,
    repo_root: str | Path | None,
    templates_dir: str | None,
    normalize: bool,
) -> str:
    try:
        from jinja2 import TemplateError as Jinja2Error

        from heurix.synthesizers.custom_templates import create_template_environment
    except ModuleNotFoundError as e:
        if (e.name or "").partition(".")[0] not in {"jinja2", "markupsafe"}:
            raise
        raise TemplateError(
            f"This repository has its own templates in '{local_dir}', and rendering them needs Jinja2. "
            'Install it with: pip install "heurix[templates]"'
        ) from e
    env = create_template_environment(repo_root=repo_root, templates_dir=templates_dir)
    try:
        rendered = env.get_template(template_name).render(**context)
        return normalize_yaml(rendered) if normalize else rendered
    except (Jinja2Error, YAMLError) as e:
        raise TemplateError(f"Can't render '{template_name}' with the templates in '{local_dir}': {e}") from e


def render_yaml_template(
    template_name: str,
    context_data: Mapping[str, Any],
    *,
    repo_root: str | Path | None = None,
    templates_dir: str | None = None,
    normalize: bool = True,
) -> str:
    """
    Render a YAML template, preferring the repository's own version of it, and optionally
    normalize the result via round-trip ruamel.yaml.
    """
    plain_context = _to_plain_data(dict(context_data))
    local_dir = resolve_templates_dir(repo_root, templates_dir)
    if local_dir is not None and any(local_dir.iterdir()):
        return _render_custom(template_name, plain_context, local_dir, repo_root, templates_dir, normalize)

    from heurix.synthesizers.builtin_templates import render_builtin

    rendered = render_builtin(template_name, plain_context)
    return normalize_yaml(rendered) if normalize else rendered
