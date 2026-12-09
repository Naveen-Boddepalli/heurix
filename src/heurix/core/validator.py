"""
Pre-Flight YAML and JSON Schema Validation.
Ensures zero invalid YAML is written to disk.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ruamel.yaml import YAML

# ---------------------------------------------------------------------------
# Minimal structural schema checker
# ---------------------------------------------------------------------------
# The schemas below only describe the rough shape of generated files, so a full
# JSON Schema implementation (jsonschema + referencing + rpds-py) is not needed.
# This supports exactly the keywords they use: type (single or list), required,
# properties, additionalProperties (as a schema), minProperties, items, oneOf.
# Unknown keywords raise so a future schema edit cannot be silently ignored.

_SUPPORTED_KEYWORDS = frozenset(
    {"type", "required", "properties", "additionalProperties", "minProperties", "items", "oneOf"}
)


def _is_type(value: Any, type_name: str) -> bool:
    if type_name == "object":
        return isinstance(value, Mapping)
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "null":
        return value is None
    if type_name == "integer":
        if isinstance(value, bool):
            return False
        return isinstance(value, int) or (isinstance(value, float) and value.is_integer())
    if type_name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    raise ValueError(f"Unsupported schema type: {type_name!r}")


def _short_repr(value: Any, limit: int = 80) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _at(path: tuple[str, ...]) -> str:
    return f" (at {'.'.join(path)})" if path else ""


def schema_errors(instance: Any, schema: Mapping[str, Any], path: tuple[str, ...] = ()) -> list[str]:
    """Return human-readable violations of ``schema`` by ``instance`` (empty when valid)."""
    unknown = set(schema) - _SUPPORTED_KEYWORDS
    if unknown:
        raise ValueError(f"Unsupported schema keyword(s): {', '.join(sorted(unknown))}")

    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_is_type(instance, t) for t in types):
            expected = ", ".join(repr(t) for t in types)
            return [f"{_short_repr(instance)} is not of type {expected}{_at(path)}"]

    errors: list[str] = []

    if "oneOf" in schema:
        matches = sum(1 for sub in schema["oneOf"] if not schema_errors(instance, sub, path))
        if matches == 0:
            errors.append(f"{_short_repr(instance)} is not valid under any of the given schemas{_at(path)}")
        elif matches > 1:
            errors.append(f"{_short_repr(instance)} is valid under more than one of the given schemas{_at(path)}")

    if isinstance(instance, Mapping):
        for key in schema.get("required", ()):
            if key not in instance:
                errors.append(f"{key!r} is a required property{_at(path)}")
        min_props = schema.get("minProperties")
        if min_props is not None and len(instance) < min_props:
            detail = "should be non-empty" if min_props == 1 else f"has fewer than {min_props} properties"
            errors.append(f"{_short_repr(instance)} {detail}{_at(path)}")
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties")
        for key, value in instance.items():
            if key in properties:
                errors.extend(schema_errors(value, properties[key], (*path, str(key))))
            elif isinstance(additional, Mapping):
                errors.extend(schema_errors(value, additional, (*path, str(key))))

    if isinstance(instance, list) and "items" in schema:
        for index, item in enumerate(instance):
            errors.extend(schema_errors(item, schema["items"], (*path, str(index))))

    return errors


# Lightweight structural schema for GitHub Actions workflow
GITHUB_WORKFLOW_SCHEMA = {
    "type": "object",
    "required": ["jobs"],
    "properties": {
        "name": {"type": "string"},
        "on": {"type": ["object", "string", "array"]},
        "permissions": {"type": ["object", "string"]},
        "concurrency": {"type": ["object", "string"]},
        "jobs": {
            "type": "object",
            "minProperties": 1,
            "additionalProperties": {
                "type": "object",
                "required": ["runs-on", "steps"],
                "properties": {
                    "runs-on": {"type": "string"},
                    "timeout-minutes": {"type": ["integer", "string"]},
                    "needs": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ]
                    },
                    "defaults": {"type": "object"},
                    "strategy": {"type": "object"},
                    "steps": {
                        "type": "array",
                        "items": {"type": "object"},
                    },
                    "services": {"type": "object"},
                },
            },
        },
    },
}

DEPENDABOT_SCHEMA = {
    "type": "object",
    "required": ["version", "updates"],
    "properties": {
        "version": {"type": "integer"},
        "updates": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["package-ecosystem", "directory", "schedule"],
            },
        },
    },
}

K8S_SCHEMA = {
    "type": "object",
    "required": ["apiVersion", "kind", "metadata"],
    "properties": {
        "apiVersion": {"type": "string"},
        "kind": {"type": "string"},
        "metadata": {"type": "object"},
    },
}


@dataclass
class ValidationOutcome:
    """Structured pre-flight validation result distinguishing critical and optional failures."""

    valid_files: dict[str, str] = field(default_factory=dict)
    critical_errors: dict[str, list[str]] = field(default_factory=dict)
    optional_warnings: dict[str, list[str]] = field(default_factory=dict)
    excluded_files: dict[str, str] = field(default_factory=dict)

    @property
    def has_critical_errors(self) -> bool:
        return bool(self.critical_errors)

    @property
    def has_warnings(self) -> bool:
        return bool(self.optional_warnings)

    @property
    def is_ok(self) -> bool:
        return not self.critical_errors


class PreflightValidator:
    """
    Validates YAML content syntax and schema conformance before disk writes.
    """

    def __init__(self):
        self.yaml = YAML(typ="safe")

    def validate(self, rel_path: str, content: str) -> tuple[bool, list[str]]:
        errors: list[str] = []

        # 1. Parse YAML syntax across all documents in stream
        try:
            raw_docs = list(self.yaml.load_all(content))
        except Exception as e:
            return False, [f"YAML Syntax Error in '{rel_path}': {e}"]

        docs = [d for d in raw_docs if d is not None]
        if not docs:
            return False, [f"YAML Content in '{rel_path}' is not a valid dictionary/mapping."]

        multi = len(docs) > 1

        schema_entry = self._select_schema(rel_path)

        # 2. Schema check across each parsed document based on file path
        for idx, doc in enumerate(docs, start=1):
            doc_suffix = f" (document {idx})" if multi else ""
            if not isinstance(doc, dict):
                errors.append(f"YAML Content in '{rel_path}'{doc_suffix} is not a valid dictionary/mapping.")
                continue

            if schema_entry is not None:
                label, schema = schema_entry
                violations = schema_errors(doc, schema)
                if violations:
                    # Report the first violation, matching the previous single-error behaviour.
                    errors.append(f"{label}{doc_suffix}: {violations[0]}")

        return (len(errors) == 0), errors

    def validate_batch(
        self,
        files: Mapping[str, str],
        strict: bool = False,
    ) -> ValidationOutcome:
        """
        Validate candidate generated files and separate fatal CI/Dependabot errors
        from non-fatal optional Kubernetes manifest warnings unless strict=True.
        """
        outcome = ValidationOutcome()
        for rel_path, content in files.items():
            is_valid, errors = self.validate(rel_path, content)
            if is_valid:
                outcome.valid_files[rel_path] = content
            elif not strict and self.is_optional_manifest(rel_path):
                outcome.optional_warnings[rel_path] = errors
                outcome.excluded_files[rel_path] = content
            else:
                outcome.critical_errors[rel_path] = errors
        return outcome

    @staticmethod
    def _normalize_rel_path(rel_path: str) -> str:
        norm = rel_path.strip().replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        return norm

    @staticmethod
    def is_optional_manifest(rel_path: str) -> bool:
        """
        Return True for optional Kubernetes manifest paths ('k8s/*' or '*.k8s.yaml'/'*.k8s.yml'),
        and False for core CI workflows and Dependabot configs.
        """
        norm = PreflightValidator._normalize_rel_path(rel_path)
        if ".github/workflows" in norm or "dependabot.yml" in norm or "dependabot.yaml" in norm:
            return False
        return norm.startswith("k8s/") or norm.endswith((".k8s.yaml", ".k8s.yml"))

    @staticmethod
    def _select_schema(rel_path: str) -> tuple[str, dict] | None:
        norm = PreflightValidator._normalize_rel_path(rel_path)
        if ".github/workflows" in norm:
            return ("GitHub Workflow Schema Error", GITHUB_WORKFLOW_SCHEMA)
        if "dependabot.yml" in norm or "dependabot.yaml" in norm:
            return ("Dependabot Schema Error", DEPENDABOT_SCHEMA)
        if norm.startswith("k8s/") or norm.endswith((".k8s.yaml", ".k8s.yml")):
            return ("Kubernetes Manifest Schema Error", K8S_SCHEMA)
        return None
