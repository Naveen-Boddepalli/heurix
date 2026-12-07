"""
Comparing runtime versions found in a workflow with what a project declares.

`hx check` compares the version a project asks for (`.nvmrc`, `engines.node`,
`requires-python`) with the versions its workflow sets up. Workflows write versions
in many equivalent ways (`18`, `18.x`, `v18`, a YAML integer), and a manifest often
gives a range (`>= 18`, `>=3.10,<4`) rather than one version. These helpers compare
them by meaning instead of by spelling.
"""

from __future__ import annotations

import math
import re

_VERSION_RE = re.compile(r"^v?(\d+)(?:\.(\d+|x|\*))?(?:\.(\d+|x|\*))?")
_COMPARATOR_RE = re.compile(r"^(>=|<=|==|!=|~=|\^|~|>|<|=)?\s*(v?\d+(?:\.(?:\d+|x|\*))*)$")
_INF = math.inf

VersionTuple = tuple[float, float, float]


def parse_version(raw: object) -> tuple[int | None, ...] | None:
    """
    Parse `18`, `18.x`, `v18.2`, `3.12.4` into a tuple of parts, None for wildcard or missing
    parts: `18.x` -> (18, None, None). Aliases (`lts/*`, `latest`, `stable`) return None.
    """
    if raw is None or isinstance(raw, bool):
        return None
    m = _VERSION_RE.match(str(raw).strip().strip("'\""))
    if not m:
        return None
    parts: list[int | None] = []
    for group in m.groups():
        parts.append(int(group) if group is not None and group.isdigit() else None)
    # Nothing after a wildcard is meaningful.
    for i, part in enumerate(parts):
        if part is None:
            parts[i:] = [None] * (len(parts) - i)
            break
    return tuple(parts)


def _as_found(parts: tuple[int | None, ...]) -> VersionTuple:
    """A found version as a point: `18.x` sets up the newest 18, so missing parts are infinite."""
    return tuple(float(p) if p is not None else _INF for p in parts)  # type: ignore[return-value]


def _as_bound(parts: tuple[int | None, ...]) -> VersionTuple:
    return tuple(float(p) if p is not None else 0.0 for p in parts)  # type: ignore[return-value]


def versions_match(expected: object, found: object) -> bool:
    """
    True when a found workflow version is the expected version written differently.

    Every part the expected version gives must be equal; a part it leaves open (`18.x`)
    matches anything. A found version that is less precise than the expected one
    (`22` for `22.11.0`) doesn't match.
    """
    exp = parse_version(expected)
    got = parse_version(found)
    if exp is None or got is None:
        return str(expected).strip() == str(found).strip()
    for e, g in zip(exp, got, strict=True):
        if e is None:
            return True
        if g != e:
            return False
    return True


def _upper_for_caret(parts: tuple[int | None, ...]) -> tuple[int | None, ...]:
    major, minor, patch = parts
    if major is None:
        return (None, None, None)
    if major > 0 or minor is None:
        return (major + 1, 0, 0)
    if minor > 0 or patch is None:
        return (0, minor + 1, 0)
    return (0, 0, (patch or 0) + 1)


def _upper_for_tilde(parts: tuple[int | None, ...], *, pep440: bool) -> tuple[int | None, ...]:
    major, minor, patch = parts
    if major is None:
        return (None, None, None)
    if pep440:
        # ~=3.10 means >=3.10,<4; ~=3.10.2 means >=3.10.2,<3.11.
        if patch is None:
            return (major + 1, 0, 0)
        return (major, (minor or 0) + 1, 0)
    if minor is None:
        return (major + 1, 0, 0)
    return (major, minor + 1, 0)


def _comparator_holds(op: str, ver: str, found: VersionTuple) -> bool | None:
    parts = parse_version(ver)
    if parts is None or parts[0] is None:
        return None
    bound = _as_bound(parts)
    if op in ("", "=", "=="):
        return all(p is None or f == p for f, p in zip(found, parts, strict=True))
    if op == "!=":
        return not all(p is None or f == p for f, p in zip(found, parts, strict=True))
    if op == ">=":
        return found >= bound
    if op == ">":
        if any(p is None for p in parts):
            # `>18.x` means a newer major than 18.
            upper = _as_bound(_upper_for_tilde(parts, pep440=False))
            return found >= upper
        return found > bound
    if op == "<=":
        if any(p is None for p in parts):
            return found < _as_bound(_upper_for_tilde(parts, pep440=False))
        return found <= bound
    if op == "<":
        return found < bound
    if op == "^":
        return bound <= found < _as_bound(_upper_for_caret(parts))
    if op in ("~", "~="):
        return bound <= found < _as_bound(_upper_for_tilde(parts, pep440=op == "~="))
    return None


def _normalise_range(spec: str) -> list[list[tuple[str, str]]] | None:
    """Split a range into OR branches of AND-ed (operator, version) comparators."""
    branches: list[list[tuple[str, str]]] = []
    for raw_branch in spec.split("||"):
        branch = raw_branch.strip()
        if not branch:
            return None
        hyphen = re.fullmatch(r"(\S+)\s+-\s+(\S+)", branch)
        if hyphen:
            branch = f">={hyphen.group(1)} <={hyphen.group(2)}"
        # Join an operator to its version (`>= 18` -> `>=18`) and treat commas as AND.
        branch = re.sub(r"(>=|<=|==|!=|~=|\^|~|>|<|=)\s+", r"\1", branch.replace(",", " "))
        comparators: list[tuple[str, str]] = []
        for token in branch.split():
            m = _COMPARATOR_RE.match(token)
            if not m:
                return None
            comparators.append((m.group(1) or "", m.group(2)))
        if not comparators:
            return None
        branches.append(comparators)
    return branches or None


def satisfies_range(found: object, spec: str) -> bool | None:
    """
    Whether the version a workflow sets up satisfies a declared range.

    Understands npm ranges (`>= 18`, `^16.9.0`, `18 || 20`, `16 - 20`) and PEP 440
    specifiers (`>=3.10,<4`, `~=3.11`). Returns None when either side can't be read
    (an alias such as `lts/*`, or range syntax this doesn't know).
    """
    parts = parse_version(found)
    if parts is None or parts[0] is None:
        return None
    branches = _normalise_range(spec)
    if branches is None:
        return None
    point = _as_found(parts)
    unknown = False
    for comparators in branches:
        results = [_comparator_holds(op, ver, point) for op, ver in comparators]
        if any(r is None for r in results):
            unknown = True
            continue
        if all(results):
            return True
    return None if unknown else False
