"""
Non-Destructive Smart Merge and AST Round-Trip Preservation.
"""

from __future__ import annotations

import io
import json
import re
from collections import Counter
from collections.abc import Iterable
from itertools import pairwise
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import CommentMark
from ruamel.yaml.scalarstring import FoldedScalarString, LiteralScalarString
from ruamel.yaml.tokens import CommentToken

from heurix.core.lockfile import locked_action_name

IDENTIFIER_KEYS = ("name", "package-ecosystem", "containerPort", "port", "id")
PROBE_HANDLER_KEYS = frozenset({"httpGet", "tcpSocket", "exec", "grpc"})
PRESERVE_MARKERS = ("@heurix:preserve", "@autoyaml:preserve")


class YamlSyntaxError(Exception):
    """Raised when existing or synthesized YAML content contains invalid syntax."""


def _line_indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _is_comment_line(line: str) -> bool:
    return line.strip().startswith("#")


def _line_has_preserve_marker(line: str) -> bool:
    hash_at = line.find("#")
    return hash_at >= 0 and any(m in line[hash_at:] for m in PRESERVE_MARKERS)


def _comment_block_start(raw_lines: list[str], line_no: int, max_col: int) -> int:
    """First line of the comment/blank block directly above `line_no` (comments no deeper than `max_col`)."""
    k = line_no - 1
    while 0 <= k < len(raw_lines):
        line = raw_lines[k]
        if not line.strip() or (_is_comment_line(line) and _line_indent(line) <= max_col):
            k -= 1
            continue
        break
    return k + 1


CommentBlock = list[tuple[int, str]]


def _comment_block(raw_lines: list[str], line_no: int, max_col: int) -> CommentBlock:
    """
    The comment lines directly above `line_no` (no deeper than `max_col`) and the blank lines
    around them, as (column, text) with text '' for a blank line. Empty when there is no comment.
    """
    block = [
        (_line_indent(raw_lines[k]), raw_lines[k].strip()) if raw_lines[k].strip() else (0, "")
        for k in range(_comment_block_start(raw_lines, line_no, max_col), min(line_no, len(raw_lines)))
    ]
    return block if any(text for _, text in block) else []


def _attach_comment_block(container: Any, key: Any, block: CommentBlock) -> None:
    """Write `block` above `key` exactly as it was: same columns, blank lines included."""
    entry = container.ca.items.setdefault(key, [None, [], None, None])
    if entry[1] is None:
        entry[1] = []
    entry[1].extend(CommentToken(f"{text}\n", CommentMark(col)) for col, text in block)


_BLOCK_SCALAR_RE = re.compile(r":\s*[|>][-+0-9]*\s*(?:#.*)?$")
_TRAILING_COMMENT_RE = re.compile(r"\s+#.*$")


def _detect_layout(raw: str) -> tuple[int, int, int, bool]:
    """
    The file's own block layout: (mapping indent, sequence indent, dash offset, starts with `---`).

    Indents are measured from each key that opens a nested block to its first child, and the
    most common values win, so a merge writes the file back the way it was laid out: `steps:`
    followed by `- run:` at the same column (`2, 2, 0`) or indented under it (`2, 4, 2`, Heurix's
    own layout and the default). Lines inside `run: |` blocks are skipped.
    """
    lines = raw.splitlines()
    content = [(i, line) for i, line in enumerate(lines) if line.strip() and not _is_comment_line(line)]
    mapping: Counter[int] = Counter()
    sequence: Counter[tuple[int, int]] = Counter()
    explicit_start = bool(content) and content[0][1].rstrip() == "---"
    skip_deeper_than: int | None = None
    for pos, (_, line) in enumerate(content):
        indent = _line_indent(line)
        if skip_deeper_than is not None:
            if indent > skip_deeper_than:
                continue
            skip_deeper_than = None
        stripped = line.strip()
        key_col = indent
        if stripped.startswith("- "):
            key_col = indent + len(stripped) - len(stripped[1:].lstrip())
        if _BLOCK_SCALAR_RE.search(stripped):
            skip_deeper_than = key_col
            continue
        if not _TRAILING_COMMENT_RE.sub("", stripped).endswith(":") or pos + 1 >= len(content):
            continue
        child = content[pos + 1][1]
        child_indent = _line_indent(child)
        child_stripped = child.strip()
        if child_stripped.startswith("- ") or child_stripped == "-":
            if child_indent >= key_col:
                after_dash = len(child_stripped[1:]) - len(child_stripped[1:].lstrip())
                offset = child_indent - key_col
                sequence[(offset + 1 + max(after_dash, 1), offset)] += 1
        elif child_indent > key_col:
            mapping[child_indent - key_col] += 1
    map_indent = mapping.most_common(1)[0][0] if mapping else 2
    seq_indent, offset = sequence.most_common(1)[0][0] if sequence else (4, 2)
    return map_indent, seq_indent, offset, explicit_start


def _strict_plain(value: Any) -> Any:
    """Plain Python data for comparing parsed YAML, keeping the scalar's kind (`true` is not `1`)."""
    if isinstance(value, dict):
        return {str(k): _strict_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_strict_plain(v) for v in value]
    for kind in (bool, int, float, str):
        if isinstance(value, kind):
            return (kind.__name__, value)
    return value


def _key_regions(node: CommentedMap, end: int) -> dict[Any, tuple[int, int]] | None:
    """
    The lines each key of a block mapping spans: from its key line up to the next key's line (or
    `end`), so a region ends with the blank and comment lines between it and the next key.
    None when the mapping can't be cut into lines (flow style, merge keys, keys sharing a line).
    """
    if node.fa.flow_style() or getattr(node, "merge", None) or not node.lc.data:
        return None
    starts = sorted((pos[0], key) for key, pos in node.lc.data.items())
    lines = [line for line, _ in starts]
    if len(set(lines)) != len(lines):
        return None
    regions = {}
    for i, (line, key) in enumerate(starts):
        regions[key] = (line, starts[i + 1][0] if i + 1 < len(starts) else end)
    return regions


def _content_end(lines: list[str], start: int, end: int) -> int:
    """Where a key's region ends without its trailing blank and full-line comment lines."""
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    return end


def _comment_text(lines: list[str]) -> list[str]:
    return [line.strip() for line in lines if line.strip()]


def _collect_splices(
    orig: Any,
    dump: Any,
    orig_lines: list[str],
    dump_lines: list[str],
    orig_end: int,
    dump_end: int,
    splices: list[tuple[int, int, int, int]],
) -> None:
    """
    Collect `(dump_start, dump_end, orig_start, orig_end)` line ranges where the dumped text of a
    key can be replaced by its original text because the key's value is unchanged. Changed block
    mappings are walked into. The blank and comment lines after a key come along only when their
    comments are the same in both texts (the merge moves or drops comments around jobs it changes).
    """
    if not isinstance(orig, CommentedMap) or not isinstance(dump, CommentedMap):
        return
    orig_regions = _key_regions(orig, orig_end)
    dump_regions = _key_regions(dump, dump_end)
    if orig_regions is None or dump_regions is None:
        return
    for key, (d_start, d_end) in dump_regions.items():
        if key not in orig_regions:
            continue
        o_start, o_end = orig_regions[key]
        o_col, d_col = orig.lc.key(key)[1], dump.lc.key(key)[1]
        if _strict_plain(orig[key]) != _strict_plain(dump[key]):
            _collect_splices(orig[key], dump[key], orig_lines, dump_lines, o_end, d_end, splices)
            continue
        if o_col != d_col or orig_lines[o_start][:o_col].strip() or dump_lines[d_start][:d_col].strip():
            continue
        o_content, d_content = _content_end(orig_lines, o_start, o_end), _content_end(dump_lines, d_start, d_end)
        if _comment_text(orig_lines[o_content:o_end]) == _comment_text(dump_lines[d_content:d_end]):
            splices.append((d_start, d_end, o_start, o_end))
        else:
            splices.append((d_start, d_content, o_start, o_content))


def _strip_parked_comments(node: Any, max_col: int) -> None:
    """
    Remove the full-line comments (indented no deeper than `max_col`) that ruamel parked at
    the tail of `node`. They were written above the item that follows `node`, and are
    re-attached to that item, so left in place they would print twice or describe the wrong
    item. The first line of a token on a plain scalar is an inline comment on that key and is kept.
    """
    while isinstance(node, (CommentedMap, CommentedSeq)) and len(node):
        last_key: Any = list(node.keys())[-1] if isinstance(node, CommentedMap) else len(node) - 1
        tokens = node.ca.items.get(last_key) if node.ca and node.ca.items else None
        if tokens:
            value = node[last_key]
            first_line_inline = not isinstance(value, (LiteralScalarString, FoldedScalarString))
            for t_idx, token in enumerate(tokens):
                val = getattr(token, "value", None)
                if not val:
                    continue
                lines = val.split("\n")
                kept = [
                    line
                    for n, line in enumerate(lines)
                    if (n == 0 and first_line_inline and not val.startswith("\n"))
                    or not (_is_comment_line(line) and _line_indent(line) <= max_col)
                ]
                if len(kept) == len(lines):
                    continue
                # Blank lines that only separated the removed comments go with them.
                while kept and not kept[-1].strip():
                    kept.pop()
                new_val = "\n".join(kept)
                if not new_val.strip():
                    tokens[t_idx] = None
                else:
                    token.value = new_val + "\n"
        node = node[last_key]


# Step names that say what a generated job runs: `Run tests (python)`, `Run E2E tests (playwright)`,
# `Lint code (python)`, `Build (rust)`. Only the languages and runners Heurix detects count, so a
# hand-written `Run tests (excluding WPT)` or `Build (release)` doesn't make a job Heurix's.
_GENERATED_TEST_STEP_RE = re.compile(
    r"^(?:(?:run tests|lint code|build) \((?:python|node|go|rust|cpp)\)|run e2e tests \((?:playwright|cypress)\))$"
)
# Runtime set up by a generated job that only installs dependencies (a package with no tests or linter).
_SETUP_ACTION_LANGUAGES = {
    "actions/setup-python": "python",
    "actions/setup-node": "node",
    "oven-sh/setup-bun": "node",
    "actions/setup-go": "go",
    "dtolnay/rust-toolchain": "rust",
}


# First comment line of every workflow Heurix writes (templates/workflows/ci.yml.j2).
_HEURIX_WORKFLOW_HEADER = "synthesized deterministically by heurix"
# A generated job whose ID is already taken by a job Heurix didn't write gets this prefix.
CONFLICT_JOB_PREFIX = "heurix-"
# `Deploy to Netlify (Production)`, `Deploy to Vercel (Production)`, `Deploy to Firebase Hosting`.
_DEPLOY_STEP_RE = re.compile(r"^deploy to (?:netlify|vercel|firebase)\b")
_MATRIX_REF_RE = re.compile(r"\bmatrix\.([A-Za-z_][\w-]*)")
# Matrix axes Heurix generates: `os` ([matrix] os in .heurix.toml) and each language's version axis.
_GENERATED_MATRIX_AXES = frozenset({"os", "python-version", "node-version", "go-version", "toolchain"})
# Step keys a generated step replaces outright; any other key on an existing step is carried over.
_GENERATED_STEP_KEYS = frozenset({"name", "uses", "run", "with", "env"})


def _is_generated_job_id(job_id: Any) -> bool:
    """True for the job IDs Heurix gives test jobs: `test`, `test-<language|package>`, `test-e2e`."""
    jid = str(job_id).removeprefix(CONFLICT_JOB_PREFIX)
    return jid == "test" or jid.startswith("test-")


def _is_heurix_workflow(raw_existing: str) -> bool:
    """True when the file starts with the comment block Heurix writes at the top of a workflow."""
    for line in raw_existing.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("#"):
            return False
        if _HEURIX_WORKFLOW_HEADER in stripped.lower():
            return True
    return False


def _written_by_heurix(job: Any, new_job: Any, heurix_workflow: bool) -> bool:
    """
    True when an existing job is one Heurix generated, so a regenerated job may update it.

    In a file that starts with Heurix's header comment, every job with a generated ID is. In any
    other file the job needs Heurix's `Checkout repository` step and either a step Heurix names
    after what the job does (`Run tests (node)`, `Lint code (python)`, `Build (rust)`, `Deploy to
    Vercel (Production)`, or the setup-and-install steps of a job with nothing to test) or only
    steps the generated job also has. A hand-written job that happens to use an ID Heurix
    generates, such as `test`, has none of these.
    """
    if not isinstance(job, dict):
        return False
    if heurix_workflow:
        return True
    if not _has_generated_checkout(job):
        return False
    if _generated_test_keys(job):
        return True
    steps = _job_steps(job)
    if any(name is not None and _DEPLOY_STEP_RE.match(name) for name in map(_normalize_step_name, steps)):
        return True
    return _exact_step_matches(steps, _job_steps(new_job)) == len(steps)


def _matrix_refs(value: Any) -> set[str]:
    """Matrix axes a value refers to (`${{ matrix.os }}` -> {"os"}), searching nested values."""
    if isinstance(value, str):
        return set(_MATRIX_REF_RE.findall(value)) if "${{" in value else set()
    if isinstance(value, dict):
        return set().union(*(_matrix_refs(v) for v in value.values())) if value else set()
    if isinstance(value, (list, tuple)):
        return set().union(*(_matrix_refs(v) for v in value)) if value else set()
    return set()


def _drops_matrix_ref(old: Any, new: Any, axes: set[str] | None) -> bool:
    """
    True when replacing `old` with `new` would lose a `${{ matrix.<axis> }}` reference to one of
    the job's matrix `axes` (None: the matrix is an expression, so any axis may exist).
    """
    lost = _matrix_refs(old) - _matrix_refs(new)
    return bool(lost if axes is None else lost & axes)


def _matrix_axes(job: Any) -> set[str] | None:
    """The job's matrix axes; None when the matrix is an expression such as `${{ fromJSON(...) }}`."""
    strategy = job.get("strategy") if isinstance(job, dict) else None
    if strategy is None:
        return set()
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    if not isinstance(strategy, dict) or (matrix is not None and not isinstance(matrix, dict)):
        return None
    if matrix is None:
        return set()
    axes = {str(axis) for axis in matrix if axis not in ("include", "exclude")}
    for extra in ("include", "exclude"):
        entries = matrix.get(extra)
        if isinstance(entries, (list, CommentedSeq)):
            axes.update(str(k) for entry in entries if isinstance(entry, dict) for k in entry)
    return axes


def _brief(value: Any) -> str:
    """Short one-line rendering of a YAML value for merge notices."""
    plain = SmartMerger._plain(value)
    text = plain if isinstance(plain, str) else json.dumps(plain, default=str, ensure_ascii=False)
    text = " ".join(str(text).split())
    return f"'{text}'" if len(text) <= 80 else f"'{text[:77]}...'"


def _job_steps(job: Any) -> list[Any]:
    steps = job.get("steps") if isinstance(job, dict) else None
    return list(steps) if isinstance(steps, (list, CommentedSeq)) else []


def _generated_test_keys(job: Any) -> frozenset[str]:
    """Names of the steps that mark `job` as a Heurix test job and say what it tests."""
    steps = _job_steps(job)
    names = [_normalize_step_name(step) for step in steps]
    keys = {n for n in names if n is not None and _GENERATED_TEST_STEP_RE.match(n)}
    if not keys and "install dependencies" in names:
        for step, name in zip(steps, names, strict=True):
            language = _SETUP_ACTION_LANGUAGES.get(_normalize_step_uses(step) or "")
            if language and name is not None and name.startswith("set up "):
                keys.add(f"install ({language})")
    return frozenset(keys)


def _has_generated_checkout(job: Any) -> bool:
    return any(
        _normalize_step_uses(step) == "actions/checkout" and _normalize_step_name(step) == "checkout repository"
        for step in _job_steps(job)
    )


def _job_working_dir(job: Any) -> str:
    defaults = job.get("defaults") if isinstance(job, dict) else None
    run = defaults.get("run") if isinstance(defaults, dict) else None
    wd = run.get("working-directory") if isinstance(run, dict) else None
    if wd is None:
        return "."
    return str(wd).strip().strip("/") or "."


def _exact_step_matches(existing_steps: list[Any], new_steps: list[Any]) -> int:
    """Count existing steps whose (uses + name) or (name + run) identity also appears in `new_steps`."""

    def _ids(step: Any) -> set[tuple[str, str, str]]:
        uses, name, run = _normalize_step_uses(step), _normalize_step_name(step), _normalize_step_run(step)
        ids: set[tuple[str, str, str]] = set()
        if uses is not None and name is not None:
            ids.add(("uses", uses, name))
        if name is not None and run is not None:
            ids.add(("run", name, run))
        return ids

    new_ids: set[tuple[str, str, str]] = set()
    for step in new_steps:
        new_ids |= _ids(step)
    return sum(1 for step in existing_steps if _ids(step) & new_ids)


def _normalize_step_uses(step: Any) -> str | None:
    """Return normalized action repository/path (without @ref) for a workflow step."""
    if not isinstance(step, (dict, CommentedMap)):
        return None
    uses = step.get("uses")
    if uses is None:
        return None
    val = str(uses).strip()
    if not val:
        return None
    return val.split("@", 1)[0].strip().lower()


_SHA40_REF_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_VERSION_REF_RE = re.compile(r"^v?(\d+(?:\.\d+)*)$")


def _version_key(ref: str) -> tuple[int, ...] | None:
    """Parse `v7`, `v7.1.0` or `7.1` into a comparable tuple; None for branches, SHAs and other refs."""
    match = _VERSION_REF_RE.match(ref)
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def _reconcile_action_ref(existing_uses: Any, new_uses: Any, keep_existing: bool = False) -> str | None:
    """Pick the `uses:` value for a generated step that replaces an existing step using the same action.

    Never moves an action backwards, so bumps made by Dependabot or by hand survive regeneration:
    - a commit SHA in the synthesized value comes from `[ci].action_shas` policy and always wins;
    - otherwise an existing commit SHA, branch or other non-version ref is the user's choice and is kept;
    - between two version tags the newer one is used, unless `keep_existing` (the workflow is in
      a lockfile, where any changed ref fails the run until the lock is updated) keeps the existing one.
    Returns None when the synthesized value should be used unchanged.
    """
    if not isinstance(existing_uses, str) or not isinstance(new_uses, str):
        return None
    if "@" not in existing_uses or "@" not in new_uses:
        return None
    ex_action, ex_ref = (part.strip() for part in existing_uses.split("@", 1))
    new_action, new_ref = (part.strip() for part in new_uses.split("@", 1))
    if ex_action.lower() != new_action.lower() or not ex_ref or ex_ref == new_ref:
        return None
    if _SHA40_REF_RE.match(new_ref):
        return None
    if keep_existing:
        return f"{new_action}@{ex_ref}"
    ex_key, new_key = _version_key(ex_ref), _version_key(new_ref)
    if ex_key is not None and new_key is not None:
        return f"{new_action}@{ex_ref}" if ex_key > new_key else None
    return f"{new_action}@{ex_ref}"


# golangci-lint step written by Heurix 0.6.0 and earlier. v1.57 was built with Go 1.22, can't
# type-check newer modules and can't read v2 configs. Heurix now generates a lint step only for
# a v2 config, so this one is dropped on regeneration unless the user preserved it.
_RETIRED_GOLANGCI_STEP = ("run golangci-lint", "golangci/golangci-lint-action", "v1.57")


# Steps earlier Heurix versions generated that fail or have nothing to run: a Python test step
# with no tests to collect (pytest and, since Python 3.12, unittest exit with status 5), a linter
# the job never installed, an E2E step with no E2E tests, the release build in a Cargo
# workspace's job, clippy with `-D warnings` in a project that doesn't run clippy, and a Node test
# step whose script runs Playwright or Cypress (the E2E job runs it). When the regenerated job has
# no such step, an unedited old one is dropped: (step name, `run` pattern, reason).
_PY_PREFIX = r"(?:(?:uv run(?: --with pytest)?|poetry run|pipenv run) )?"
_RETIRED_RUN_STEPS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "run tests (python)",
        re.compile(rf"^{_PY_PREFIX}python (?:-m (?:pytest|unittest discover)|manage\.py test)$"),
        "no Python tests for it to collect; add tests and re-run hx generate to get it back",
    ),
    (
        "lint code (python)",
        re.compile(rf"^{_PY_PREFIX}(?:ruff check|flake8) \.$"),
        "the job doesn't install the linter; add it to the dev dependencies to get the step back",
    ),
    (
        "run e2e tests (playwright)",
        re.compile(rf"^{_PY_PREFIX}python -m pytest (?:tests/e2e|e2e|-k e2e)$"),
        "no Python end-to-end tests for it to collect",
    ),
    (
        "run tests (node)",
        re.compile(r"^(?:npm|pnpm|yarn) test$|^bun run test$"),
        "the package's test script runs its end-to-end tests, which the E2E job runs with browsers set up",
    ),
    (
        "lint code (rust)",
        re.compile(r"^cargo clippy(?: --workspace --all-targets)? -- -D warnings$"),
        "the project doesn't run clippy itself; add a clippy.toml or [lints.clippy] to get it back",
    ),
    (
        "build (rust)",
        re.compile(r"^cargo build --release$"),
        "a Cargo workspace's job runs `cargo test --workspace`, which already compiles the code",
    ),
    (
        "install playwright browsers",
        re.compile(rf"^{_PY_PREFIX}(?:npx |pnpm exec |yarn |bunx )?(?:python -m )?playwright install(?: .*)?$"),
        "the job no longer runs Playwright tests",
    ),
)


def _retired_generated_step_reason(step: Any) -> str | None:
    """Why a step an earlier Heurix generated is dropped when the regenerated job has no step like it."""
    if not isinstance(step, (dict, CommentedMap)):
        return None
    name = _normalize_step_name(step)
    with_cfg = step.get("with")
    if isinstance(with_cfg, (dict, CommentedMap)) and not set(with_cfg) - {"version", "working-directory"}:
        golangci_name, action, version = _RETIRED_GOLANGCI_STEP
        if (
            name == golangci_name
            and _normalize_step_uses(step) == action
            and str(with_cfg.get("version", "")).strip() == version
        ):
            return (
                "golangci-lint v1.57 can't lint current Go modules; add a golangci-lint v2 config to get a lint "
                "step back"
            )
    if (
        isinstance(name, str)
        and re.fullmatch(r"set up python(?: \S+)?", name)
        and _normalize_step_uses(step) == "actions/setup-python"
        and set(step) <= {"name", "uses", "with"}
        and (not isinstance(with_cfg, (dict, CommentedMap)) or not set(with_cfg) - {"python-version"})
    ):
        # Kept only when the regenerated job has no setup-python step: a uv job, where
        # setup-uv's python-version now installs Python.
        return "setup-uv installs the Python version now"
    run = step.get("run")
    if not isinstance(run, str) or set(step) - {"name", "run", "env", "working-directory"}:
        return None
    for step_name, pattern, reason in _RETIRED_RUN_STEPS:
        if name == step_name and pattern.match(run.strip()):
            return reason
    return None


def _normalize_step_name(step: Any) -> str | None:
    """Return normalized lowercase name for a workflow step."""
    if not isinstance(step, (dict, CommentedMap)):
        return None
    name = step.get("name")
    if name is None:
        return None
    val = str(name).strip().lower()
    return val if val else None


def _normalize_step_run(step: Any) -> str | None:
    """Return whitespace-normalized run command for a workflow step."""
    if not isinstance(step, (dict, CommentedMap)):
        return None
    run = step.get("run")
    if run is None:
        return None
    val = " ".join(str(run).split())
    return val if val else None


_HPA_METRIC_SUBKEYS = ("resource", "pods", "object", "external", "containerResource")


def _extract_hpa_metric_key(item: Any) -> tuple[str, str] | None:
    """Extract (type, metric_name) identity for Kubernetes HPA v2 spec.metrics items."""
    if not isinstance(item, (dict, CommentedMap)) or "type" not in item:
        return None
    metric_type = item.get("type")
    if metric_type is None:
        return None
    for subkey in _HPA_METRIC_SUBKEYS:
        submetric = item.get(subkey)
        if isinstance(submetric, (dict, CommentedMap)):
            metric_name = submetric.get("name")
            if metric_name is None and isinstance(submetric.get("metric"), (dict, CommentedMap)):
                metric_name = submetric["metric"].get("name")
            if metric_name is not None and str(metric_name).strip():
                return (str(metric_type), str(metric_name))
    return None


def _get_entity_identifier(item: Any) -> tuple[str, Any] | None:
    """Extract the primary identity key/value pair from a YAML mapping sequence item."""
    if isinstance(item, (dict, CommentedMap)):
        hpa_key = _extract_hpa_metric_key(item)
        if hpa_key is not None:
            return ("__hpa_metric__", hpa_key)
        for key in IDENTIFIER_KEYS:
            if key in item:
                return (key, item[key])
    return None


def _sequence_items_match(ex_item: Any, new_item: Any, ident_key: str, ident_val: Any) -> bool:
    """Return True if an existing sequence mapping represents the same entity as new_item."""
    if ident_key == "__hpa_metric__":
        return _extract_hpa_metric_key(ex_item) == ident_val

    if not isinstance(ex_item, (dict, CommentedMap)) or ex_item.get(ident_key) != ident_val:
        return False

    # Disambiguate Dependabot entries targeting the same ecosystem in different directories
    if ident_key == "package-ecosystem":
        for dir_key in ("directory", "directories"):
            if dir_key in ex_item and dir_key in new_item:
                if ex_item.get(dir_key) != new_item.get(dir_key):
                    return False

    # Disambiguate Kubernetes port definitions sharing a port number on distinct protocols
    if ident_key in ("port", "containerPort"):
        if "protocol" in ex_item and "protocol" in new_item:
            if ex_item.get("protocol") != new_item.get("protocol"):
                return False

    return True


def deep_merge_nodes(existing: Any, new: Any) -> Any:
    """
    Recursively merge 'new' into 'existing' in-place.
    Precedence: existing user-defined values and attached comments are preserved.
    Missing keys and unmatched sequence entities are inserted.
    """
    if isinstance(existing, (dict, CommentedMap)) and isinstance(new, (dict, CommentedMap)):
        has_probe_handler = any(pk in existing for pk in PROBE_HANDLER_KEYS)
        for k, v in new.items():
            if k not in existing:
                if has_probe_handler and k in PROBE_HANDLER_KEYS:
                    continue
                existing[k] = v
            elif existing[k] is None and isinstance(v, (dict, CommentedMap, list, CommentedSeq)):
                existing[k] = v
            else:
                deep_merge_nodes(existing[k], v)
        return existing

    if isinstance(existing, (list, CommentedSeq)) and isinstance(new, (list, CommentedSeq)):
        for new_item in new:
            ident = _get_entity_identifier(new_item)
            if ident is not None:
                ident_key, ident_val = ident
                matched_target = None
                for ex_item in existing:
                    if _sequence_items_match(ex_item, new_item, ident_key, ident_val):
                        matched_target = ex_item
                        break
                if matched_target is not None:
                    deep_merge_nodes(matched_target, new_item)
                else:
                    existing.append(new_item)
            else:
                if new_item not in existing:
                    existing.append(new_item)
        return existing

    # Scalar or mismatched types: preserve existing user value
    return existing


def _get_doc_identity(doc: Any) -> tuple[str | None, str | None] | None:
    """Extract (kind, metadata.name) identity for Kubernetes multi-document correlation."""
    if not isinstance(doc, (dict, CommentedMap)):
        return None
    kind = doc.get("kind")
    metadata = doc.get("metadata")
    name = metadata.get("name") if isinstance(metadata, (dict, CommentedMap)) else None
    if kind is None and name is None:
        return None
    return (
        str(kind) if kind is not None else None,
        str(name) if name is not None else None,
    )


class SmartMerger:
    """
    Round-trip AST merger that preserves comments, custom jobs, and
    # @heurix:preserve / # @autoyaml:preserve directives.
    """

    def __init__(
        self,
        authoritative_trigger_paths: bool = False,
        policy_pinned_actions: Iterable[str] = (),
        harden: bool = False,
    ):
        # When True (`.heurix.toml` sets [ci].paths / paths_ignore), the generated
        # push/pull_request path filters replace whatever the existing file has.
        self.authoritative_trigger_paths = authoritative_trigger_paths
        # Actions whose ref `.heurix.toml` sets ([ci].action_versions / action_shas). Their generated
        # ref always wins; every other action keeps an existing ref that is newer or user-chosen.
        self.policy_pinned_actions = frozenset(a.strip().lower() for a in policy_pinned_actions)
        # `[ci] harden = true`: add the hardening keys an existing workflow lacks (top-level
        # `permissions` / `concurrency`, job `timeout-minutes`, checkout `persist-credentials`).
        # Without it, an existing workflow keeps exactly the hardening it already has.
        self.harden = harden
        # Set per file by the caller. None: the workflow isn't in actions.lock. Otherwise it is, and
        # this maps each locked action (lowercased) to its locked ref: existing refs are kept exactly
        # (`gh actions-lock --relock` and Dependabot move them) and new steps reuse a locked ref.
        self.locked_action_refs: dict[str, str] | None = None
        self.yaml = YAML()
        self.yaml.preserve_quotes = True
        self.yaml.indent(mapping=2, sequence=4, offset=2)
        # Match the template renderer's width so merged output never re-wraps long scalars.
        self.yaml.width = 4096
        # Human-readable notes about existing values the last merge replaced.
        self.replaced: list[str] = []
        # Hardening keys the last merge added to an existing workflow (only with `harden`).
        self.hardened: list[str] = []
        # Generated jobs the last merge renamed or removed, and `needs:` entries updated to match.
        self.retired: list[str] = []
        # Hand-written jobs with an ID Heurix generates, kept as they are, and the ID Heurix's job got.
        self.kept: list[str] = []
        # Matrix axes of the job being merged (None: unknown), for `_drops_matrix_ref`.
        self._axes: set[str] | None = set()

    def merge_yaml(self, existing_content: str, new_content: str) -> str:
        """
        Merges new_content into existing_content non-destructively.
        Raises YamlSyntaxError if existing_content cannot be parsed.
        """
        self.replaced = []
        self.hardened = []
        self.retired = []
        self.kept = []
        if not existing_content.strip():
            return new_content

        try:
            existing_docs = [d for d in self.yaml.load_all(existing_content) if d is not None]
        except Exception as e:
            raise YamlSyntaxError(f"Existing YAML has invalid syntax and cannot be safely merged: {e}") from e

        try:
            new_docs = [d for d in self.yaml.load_all(new_content) if d is not None]
        except Exception as e:
            raise YamlSyntaxError(f"Synthesized YAML has invalid syntax and cannot be merged: {e}") from e

        if not existing_docs or not new_docs:
            return new_content
        # The merge changes the parsed tree in place, so keep an untouched copy for splicing.
        original_doc = self.yaml.load(existing_content) if len(existing_docs) == 1 else None

        # Multi-document YAML path
        if len(existing_docs) > 1 or len(new_docs) > 1:
            merged_docs = self._merge_multidoc(existing_docs, new_docs)
            return self._dump(merged_docs, existing_content, multi=True)

        # Single-document YAML path
        existing_doc = existing_docs[0]
        new_doc = new_docs[0]

        if not isinstance(existing_doc, (dict, CommentedMap)) or not isinstance(new_doc, (dict, CommentedMap)):
            return new_content

        # Specialized merger for GitHub Actions workflows
        if "jobs" in new_doc and "jobs" in existing_doc:
            merged_doc = self._merge_github_workflow(existing_doc, new_doc, existing_content)
        else:
            if _is_heurix_workflow(existing_content):
                self._retire_run_as_non_root(existing_doc, new_doc)
            merged_doc = deep_merge_nodes(existing_doc, new_doc)

        return self._splice_unchanged(original_doc, existing_content, self._dump(merged_doc, existing_content))

    def _splice_unchanged(self, original_doc: Any, original: str, dumped: str) -> str:
        """
        Put back the original text of every mapping key whose value the merge left unchanged.

        ruamel re-emits the whole file in one layout, so without this a job the merge never touched
        could still change on disk: a second sequence indentation in the same file, a multi-line flow
        list, `run :`, a whitespace-only line. Keys whose value changed are walked into, so only
        the parts that really changed keep ruamel's layout. The result must parse to the same data
        as `dumped`, or `dumped` is returned.
        """
        if not isinstance(original_doc, CommentedMap) or "\t" in original:
            return dumped
        try:
            dumped_doc = self.yaml.load(dumped)
        except Exception:
            return dumped
        if not isinstance(dumped_doc, CommentedMap):
            return dumped
        # Without the empty string after the final newline: it isn't a blank line of the last key.
        orig_lines = original.replace("\r\n", "\n").removesuffix("\n").split("\n")
        dump_lines = dumped.removesuffix("\n").split("\n")
        splices: list[tuple[int, int, int, int]] = []
        _collect_splices(original_doc, dumped_doc, orig_lines, dump_lines, len(orig_lines), len(dump_lines), splices)
        if not splices:
            return dumped
        out = list(dump_lines)
        for d_start, d_end, o_start, o_end in sorted(splices, reverse=True):
            out[d_start:d_end] = orig_lines[o_start:o_end]
        spliced = "\n".join(out)
        if dumped.endswith("\n") and not spliced.endswith("\n"):
            spliced += "\n"
        try:
            same = _strict_plain(self.yaml.load(spliced)) == _strict_plain(dumped_doc)
        except Exception:
            same = False
        return spliced if same else dumped

    def _retire_run_as_non_root(self, existing_doc: Any, new_doc: Any) -> None:
        """
        Drop the `runAsNonRoot: true` Heurix 0.6.0 put on every Deployment when the regenerated
        one leaves it out because the image runs as root (or as a user name with no known UID).
        The kubelet refuses to start such a pod, so keeping it would keep the Deployment broken.
        """

        def pod_security(doc: Any) -> Any:
            if not isinstance(doc, (dict, CommentedMap)) or doc.get("kind") != "Deployment":
                return None
            node: Any = doc
            for key in ("spec", "template", "spec", "securityContext"):
                node = node.get(key) if isinstance(node, (dict, CommentedMap)) else None
            return node if isinstance(node, (dict, CommentedMap)) else None

        existing_sec = pod_security(existing_doc)
        new_sec = pod_security(new_doc)
        if existing_sec is None or new_sec is None or "runAsNonRoot" in new_sec:
            return
        if existing_sec.get("runAsNonRoot") is not True or "runAsUser" in existing_sec:
            return
        if self._key_has_inline_preserve(existing_sec, "runAsNonRoot"):
            return
        del existing_sec["runAsNonRoot"]
        self.retired.append(
            "spec.template.spec.securityContext.runAsNonRoot: removed (the image runs as root, so the "
            "pod would never start; add a numeric USER to the Dockerfile or set [kubernetes] run_as_user)"
        )

    def _dump(self, data: Any, existing_content: str, multi: bool = False) -> str:
        """Write merged YAML with the existing file's indentation and `---` start marker."""
        mapping, sequence, offset, explicit_start = _detect_layout(existing_content)
        self.yaml.indent(mapping=mapping, sequence=sequence, offset=offset)
        self.yaml.explicit_start = explicit_start and not multi
        stream = io.StringIO()
        try:
            if multi:
                self.yaml.dump_all(data, stream)
            else:
                self.yaml.dump(data, stream)
        finally:
            self.yaml.indent(mapping=2, sequence=4, offset=2)
            self.yaml.explicit_start = None
        return stream.getvalue()

    def _merge_multidoc(self, existing_docs: list[Any], new_docs: list[Any]) -> list[Any]:
        """
        Merge multi-document YAML streams by correlating documents on (kind, metadata.name).
        Existing unmatched documents are preserved; new unmatched documents are appended.
        """
        merged_docs: list[Any] = list(existing_docs)
        matched_existing_indices: set[int] = set()

        for new_doc in new_docs:
            new_ident = _get_doc_identity(new_doc)
            matched_idx: int | None = None

            if new_ident is not None:
                for idx, ex_doc in enumerate(merged_docs):
                    if idx in matched_existing_indices:
                        continue
                    if _get_doc_identity(ex_doc) == new_ident:
                        matched_idx = idx
                        break

            if matched_idx is not None:
                matched_existing_indices.add(matched_idx)
                ex_doc = merged_docs[matched_idx]
                if isinstance(ex_doc, (dict, CommentedMap)) and isinstance(new_doc, (dict, CommentedMap)):
                    merged_docs[matched_idx] = deep_merge_nodes(ex_doc, new_doc)
            else:
                if new_ident is None and new_doc in merged_docs:
                    continue
                merged_docs.append(new_doc)

        return merged_docs

    def _sync_policy_trigger_paths(self, trigger: str, ex_trigger: Any, new_trigger: Any) -> None:
        """Make an existing trigger's `paths` / `paths-ignore` match the policy-driven output."""
        for key in ("paths", "paths-ignore"):
            new_val = new_trigger.get(key)
            if key not in ex_trigger and new_val is None:
                continue
            old_val = ex_trigger.get(key)
            old_plain = list(old_val) if isinstance(old_val, (list, CommentedSeq)) else old_val
            new_plain = list(new_val) if isinstance(new_val, (list, CommentedSeq)) else new_val
            if old_plain == new_plain:
                continue
            if key in ex_trigger:
                self.replaced.append(f"on.{trigger}.{key}: {old_plain} -> {new_plain}")
            if new_val is None:
                del ex_trigger[key]
            else:
                ex_trigger[key] = new_val

    def _merge_github_workflow(
        self,
        existing: dict[Any, Any],
        new: dict[Any, Any],
        raw_existing: str,
    ) -> dict[Any, Any]:
        result = existing.copy()
        if self.locked_action_refs:
            self._prefer_locked_refs(new, self.locked_action_refs)

        # Update metadata if needed, but preserve user triggers if customized
        if "name" in new and "name" not in result:
            result["name"] = new["name"]

        # An existing `on:` block is kept as written. Only `[ci].paths` / `paths_ignore` in
        # `.heurix.toml` change its path filters: an inferred monorepo filter would stop the
        # workflow's other jobs from running for changes outside the packages Heurix found.
        existing_on = result.get("on")
        new_on = new.get("on")
        if (
            self.authoritative_trigger_paths
            and isinstance(existing_on, (dict, CommentedMap))
            and isinstance(new_on, (dict, CommentedMap))
        ):
            for trigger in ("push", "pull_request"):
                ex_trigger = existing_on.get(trigger)
                new_trigger = new_on.get(trigger)
                if isinstance(ex_trigger, (dict, CommentedMap)) and isinstance(new_trigger, (dict, CommentedMap)):
                    self._sync_policy_trigger_paths(str(trigger), ex_trigger, new_trigger)

        if self.harden:
            for key in ("permissions", "concurrency"):
                if key in new and key not in result:
                    before = "on" if "on" in result else "jobs"
                    self._insert_near(result, key, new[key], before=before)
                    self.hardened.append(key)

        # Jobs the user wrote (deploy, slack_notify, or a hand-written `test`) are kept as they are.
        existing_jobs = result.get("jobs", CommentedMap())
        if not isinstance(existing_jobs, dict):
            existing_jobs = CommentedMap()
        new_jobs, kept_as_is = self._assign_job_ids(existing_jobs, new.get("jobs", CommentedMap()), raw_existing)

        job_comments = self._take_job_comments(existing_jobs, raw_existing.splitlines())
        renamed, removed = self._retire_generated_jobs(existing_jobs, new_jobs, raw_existing, keep=kept_as_is)
        retired_ids = set(renamed.values()) | removed
        sources = {job_id: (job_id if job_id in existing_jobs else renamed.get(job_id)) for job_id in new_jobs}

        browser_dirs = {
            _job_working_dir(job)
            for job in new_jobs.values()
            if isinstance(job, dict)
            for step in job.get("steps") or []
            if _normalize_step_name(step) in {"run e2e tests (playwright)", "run e2e tests (cypress)"}
        }
        merged_jobs = CommentedMap()
        for job_id in self._job_order(existing_jobs, new_jobs, sources, retired_ids):
            source_id = sources.get(job_id) if job_id in new_jobs else None
            if job_id not in new_jobs:
                merged_jobs[job_id] = existing_jobs[job_id]
            elif source_id is not None:
                # Update the generated job (or the job it was generated as before a rename)
                merged_jobs[job_id] = self._merge_job(
                    existing_jobs[source_id],
                    new_jobs[job_id],
                    raw_existing,
                    job_id=str(job_id),
                    browser_tests=_job_working_dir(new_jobs[job_id]) in browser_dirs,
                )
            else:
                merged_jobs[job_id] = new_jobs[job_id]

        self._redirect_needs(merged_jobs, {old: new for new, old in renamed.items()}, removed)
        sources = {job_id: sources.get(job_id, job_id) if job_id in new_jobs else job_id for job_id in merged_jobs}
        ex_items = existing_jobs.ca.items if isinstance(existing_jobs, CommentedMap) else {}
        for job_id, source_id in sources.items():
            block = job_comments.get(source_id) if source_id is not None else None
            if block:
                _attach_comment_block(merged_jobs, job_id, block)
            # The comment at the end of the job's key line (slot 2) and comments just inside the
            # job, above its first key (slot 3), belong to the parent; carry them over too.
            ex_entry = ex_items.get(source_id) if source_id is not None else None
            if ex_entry:
                entry = merged_jobs.ca.items.setdefault(job_id, [None, [], None, None])
                for slot in (2, 3):
                    if len(ex_entry) > slot and ex_entry[slot] and not entry[slot]:
                        entry[slot] = ex_entry[slot]
        result["jobs"] = merged_jobs
        return result

    @staticmethod
    def _take_job_comments(jobs: Any, raw_lines: list[str]) -> dict[Any, CommentBlock]:
        """
        Comment block above each job key after the first, keyed by job id, with the key's column.

        ruamel keeps those lines at the tail of the previous job, so a regenerated job would drop
        the comments describing the job after it. They are removed there and re-attached to the
        job they were written above. The first job's comments sit on the `jobs:` key and stay put.
        """
        lc = getattr(jobs, "lc", None)
        if lc is None or not raw_lines or not isinstance(jobs, CommentedMap) or len(jobs) < 2:
            return {}
        job_ids = list(jobs.keys())
        comments: dict[Any, CommentBlock] = {}
        for prev_id, job_id in pairwise(job_ids):
            try:
                line_no, col = lc.key(job_id)
            except Exception:
                continue
            block = _comment_block(raw_lines, line_no, col)
            if block:
                _strip_parked_comments(jobs[prev_id], col)
                comments[job_id] = block
        return comments

    @staticmethod
    def _job_preserve_markers(jobs: Any, raw_lines: list[str]) -> dict[str, tuple[bool, bool]] | None:
        """
        Per job ID: (marked on the job itself, marked anywhere in the job).

        The job itself is marked by a preserve directive on its key line or in the comment block
        directly above it. "Anywhere" adds directives on its keys and steps. Returns None when
        line information is unavailable.
        """
        lc = getattr(jobs, "lc", None)
        keys = list(jobs.keys()) if isinstance(jobs, dict) else []
        if lc is None or not raw_lines or not keys:
            return None
        try:
            positions = [lc.key(k) for k in keys]
        except Exception:
            return None

        above_start = [_comment_block_start(raw_lines, line_no, col) for line_no, col in positions]
        markers: dict[str, tuple[bool, bool]] = {}
        for i, (key, (line_no, col)) in enumerate(zip(keys, positions, strict=True)):
            if i + 1 < len(positions):
                end = above_start[i + 1]
            else:
                # Last job: its lines run until a line left of or level with its key.
                end = line_no + 1
                while end < len(raw_lines):
                    line = raw_lines[end]
                    if line.strip() and _line_indent(line) <= col and not _is_comment_line(line):
                        break
                    if _is_comment_line(line) and _line_indent(line) < col:
                        break
                    end += 1
            own = any(_line_has_preserve_marker(raw_lines[k]) for k in range(above_start[i], line_no + 1))
            anywhere = own or any(
                _line_has_preserve_marker(raw_lines[k]) for k in range(line_no + 1, min(end, len(raw_lines)))
            )
            markers[str(key)] = (own, anywhere)
        return markers

    def _assign_job_ids(self, existing_jobs: Any, new_jobs: Any, raw_existing: str) -> tuple[CommentedMap, set[Any]]:
        """
        Decide which existing job each generated job updates.

        A generated job updates the existing job with its ID only when Heurix wrote that job (see
        `_written_by_heurix`). When the user wrote it, theirs is kept untouched and the generated
        job is added as `heurix-<id>` (listed in `self.kept`), with `needs:` in the other
        generated jobs pointing at the new ID. A job with a preserve directive on or above its key
        is kept as it is, and Heurix adds no job of its own in its place.

        Returns the generated jobs keyed by the IDs they get, and the existing IDs to keep as is.
        """
        if not isinstance(new_jobs, dict):
            return CommentedMap(), set()
        heurix_workflow = _is_heurix_workflow(raw_existing)
        markers = self._job_preserve_markers(existing_jobs, raw_existing.splitlines()) or {}
        final_ids: dict[Any, Any] = {}
        kept: set[Any] = set()
        for job_id, new_job in new_jobs.items():
            final = job_id
            if job_id in existing_jobs and not markers.get(str(job_id), (False, False))[0]:
                if not _written_by_heurix(existing_jobs[job_id], new_job, heurix_workflow):
                    kept.add(job_id)
                    final = f"{CONFLICT_JOB_PREFIX}{job_id}"
                    counter = 2
                    # An existing `heurix-<id>` job is the one an earlier merge added: update it.
                    while final in new_jobs:
                        final = f"{CONFLICT_JOB_PREFIX}{job_id}-{counter}"
                        counter += 1
                    self.kept.append(
                        f"jobs.{job_id}: Heurix didn't generate it, so it is left alone; Heurix's job is "
                        f"added as jobs.{final}"
                    )
            if final in existing_jobs and markers.get(str(final), (False, False))[0]:
                kept.add(final)
                continue
            final_ids[job_id] = final

        assigned = CommentedMap()
        renames = {old: new for old, new in final_ids.items() if old != new}
        for job_id, final in final_ids.items():
            job = new_jobs[job_id]
            needs = job.get("needs") if renames and isinstance(job, dict) else None
            if isinstance(needs, str) and needs in renames:
                job = job.copy()
                job["needs"] = renames[needs]
            elif isinstance(needs, (list, CommentedSeq)) and any(dep in renames for dep in needs):
                job = job.copy()
                job["needs"] = [renames.get(dep, dep) for dep in needs]
            assigned[final] = job
        return assigned, kept

    @staticmethod
    def _job_order(existing_jobs: Any, new_jobs: Any, sources: dict[Any, Any], retired: set[Any]) -> list[Any]:
        """
        Job IDs in the order the merged workflow lists them.

        Existing jobs keep their places; a generated job that updates one takes its place. A
        generated job with no existing counterpart goes right after the generated job before it,
        or before the first generated job already placed, or at the end.
        """
        placed_from = {source: job_id for job_id, source in sources.items() if source is not None}
        order: list[Any] = []
        for job_id in existing_jobs:
            if job_id in placed_from:
                order.append(placed_from[job_id])
            elif job_id not in retired and job_id not in new_jobs:
                order.append(job_id)
        last: int | None = None
        for job_id in new_jobs:
            if job_id in order:
                last = order.index(job_id)
                continue
            if last is None:
                placed = [order.index(j) for j in new_jobs if j in order]
                pos = min(placed) if placed else len(order)
            else:
                pos = last + 1
            order.insert(pos, job_id)
            last = pos
        return order

    def _retire_generated_jobs(
        self, existing_jobs: Any, new_jobs: Any, raw_existing: str, keep: Iterable[Any] = ()
    ) -> tuple[dict[Any, Any], set[Any]]:
        """
        Find existing jobs Heurix generated under an ID it no longer produces.

        Job IDs follow the repository's shape: one root language gives `test`, several give
        `test-<language>`, monorepo packages give `test-<package>`. When that shape changes, the old
        job would otherwise be kept as if the user wrote it and run the same tests twice.

        An existing job counts as generated when its ID has that form and it has Heurix's
        `Checkout repository` step and a `Run tests (<language>)` / `Run E2E tests (<runner>)` step.
        Such a job is:
        - renamed: merged into the new job that tests the same thing, so edits and preserved steps
          or keys carry over (returned as {new_id: old_id});
        - removed: when nothing it tests is generated any more, or its package directory no longer
          has a job (returned in the set).
        A job with a preserve directive on or above its key is left as it is, and a job with one
        anywhere inside it is never removed. Jobs that don't look generated are custom and kept.
        """
        kept = set(keep)
        orphans = [
            jid for jid in existing_jobs if jid not in new_jobs and jid not in kept and _is_generated_job_id(jid)
        ]
        if not orphans:
            return {}, set()
        markers = self._job_preserve_markers(existing_jobs, raw_existing.splitlines())
        if markers is None:
            return {}, set()

        orphan_keys: dict[Any, frozenset[str]] = {}
        for jid in orphans:
            job = existing_jobs[jid]
            own_marker, _ = markers.get(str(jid), (True, True))
            if own_marker or not isinstance(job, dict) or not _has_generated_checkout(job):
                continue
            keys = _generated_test_keys(job)
            if keys:
                orphan_keys[jid] = keys
        if not orphan_keys:
            return {}, set()

        new_keys = {jid: _generated_test_keys(job) for jid, job in new_jobs.items() if isinstance(job, dict)}
        candidates = [jid for jid in new_keys if jid not in existing_jobs]

        scored: list[tuple[tuple[int, int, int], int, int, Any, Any]] = []
        for o_idx, old_id in enumerate(orphan_keys):
            old_job = existing_jobs[old_id]
            for c_idx, new_id in enumerate(candidates):
                shared = orphan_keys[old_id] & new_keys[new_id]
                if not shared:
                    continue
                new_job = new_jobs[new_id]
                score = (
                    len(shared),
                    _exact_step_matches(_job_steps(old_job), _job_steps(new_job)),
                    int(_job_working_dir(old_job) == _job_working_dir(new_job)),
                )
                scored.append((score, o_idx, c_idx, old_id, new_id))
        scored.sort(key=lambda item: (tuple(-s for s in item[0]), item[1], item[2]))

        renamed: dict[Any, Any] = {}
        for _, _, _, old_id, new_id in scored:
            if old_id in renamed.values() or new_id in renamed:
                continue
            renamed[new_id] = old_id
            self.retired.append(f"jobs.{old_id}: renamed to jobs.{new_id} (your changes to it are carried over)")

        produced_keys: set[str] = set().union(*new_keys.values()) if new_keys else set()
        produced_dirs = {_job_working_dir(job) for job in new_jobs.values() if isinstance(job, dict)}
        removed: set[Any] = set()
        for old_id, keys in orphan_keys.items():
            if old_id in renamed.values() or markers.get(str(old_id), (True, True))[1]:
                continue
            old_dir = _job_working_dir(existing_jobs[old_id])
            if not (keys & produced_keys) or (old_dir != "." and old_dir not in produced_dirs):
                removed.add(old_id)
                self.retired.append(f"jobs.{old_id}: removed (Heurix no longer generates this job)")
        return renamed, removed

    def _redirect_needs(self, jobs: Any, renamed: dict[Any, Any], removed: set[Any]) -> None:
        """Point `needs:` at renamed jobs and drop removed ones, so the workflow stays valid."""
        if not renamed and not removed:
            return
        for job_id, job in jobs.items():
            if not isinstance(job, dict) or "needs" not in job or self._key_has_inline_preserve(job, "needs"):
                continue
            needs = job["needs"]
            if isinstance(needs, (list, CommentedSeq)):
                updated: list[Any] = []
                for dep in needs:
                    target = renamed.get(dep, None if dep in removed else dep)
                    if target is not None and target not in updated:
                        updated.append(target)
                if updated == list(needs):
                    continue
                self.retired.append(f"jobs.{job_id}.needs: {list(needs)} -> {updated}")
                if updated:
                    needs[:] = updated
                else:
                    del job["needs"]
            elif needs in renamed:
                self.retired.append(f"jobs.{job_id}.needs: '{needs}' -> '{renamed[needs]}'")
                job["needs"] = renamed[needs]
            elif needs in removed:
                self.retired.append(f"jobs.{job_id}.needs: '{needs}' removed")
                del job["needs"]

    @staticmethod
    def _step_positions(seq: Any) -> list[tuple[int, int]] | None:
        """(line, content column) of each step in the source, or None without line information."""
        lc = getattr(seq, "lc", None)
        if lc is None or not isinstance(seq, CommentedSeq):
            return None
        try:
            return [lc.item(i) for i in range(len(seq))]
        except Exception:
            return None

    @staticmethod
    def _classify_preserved_steps(seq: Any, raw_lines: list[str]) -> list[tuple[bool, bool]] | None:
        """
        Read preserve directives from the source text, per step: (preserved, internal).

        `internal` means the directive sits inside the step's own lines (e.g. inline on
        `- name: X  # @heurix:preserve`) and travels with the step object. Otherwise it is
        a full-line comment directly above the step. ruamel parks that comment at the tail
        of the previous step, at a depth that depends on how that step ends (plain scalar,
        `with:` mapping, `run: |` block), so the source lines are the reliable signal.

        Returns None when line information is unavailable.
        """
        lc = getattr(seq, "lc", None)
        if lc is None or not raw_lines or not len(seq):
            return None
        try:
            positions = [lc.item(i) for i in range(len(seq))]
        except Exception:
            return None

        _indent, _is_comment, _has_marker = _line_indent, _is_comment_line, _line_has_preserve_marker

        # Comment block directly above each step: comment/blank lines no deeper than the
        # step's content column (deeper lines are the previous step's block scalar body).
        above_start: list[int] = []
        above_marker: list[bool] = []
        for line_no, content_col in positions:
            start = _comment_block_start(raw_lines, line_no, content_col)
            above_start.append(start)
            above_marker.append(any(_has_marker(raw_lines[k]) for k in range(start, min(line_no, len(raw_lines)))))

        result: list[tuple[bool, bool]] = []
        for i, (line_no, content_col) in enumerate(positions):
            if i + 1 < len(positions):
                end = above_start[i + 1]
            else:
                # Last step: its lines run until a non-comment line at or left of the dash.
                dash_col = max(content_col - 2, 0)
                end = line_no + 1
                while end < len(raw_lines):
                    line = raw_lines[end]
                    if line.strip() and not _is_comment(line) and _indent(line) <= dash_col:
                        break
                    if _is_comment(line) and _indent(line) < dash_col:
                        break
                    end += 1
            internal = any(_has_marker(raw_lines[k]) for k in range(line_no, min(end, len(raw_lines))))
            result.append((above_marker[i] or internal, internal))
        return result

    def _prefer_locked_refs(self, new_doc: Any, locked: dict[str, str]) -> None:
        """Point generated steps at the ref actions.lock already pins for the same action.

        Avoids lockfile churn (a new job's checkout reuses the locked `v7.0.1` instead of `v7`).
        Policy-pinned actions keep their configured ref.
        """
        jobs = new_doc.get("jobs") if isinstance(new_doc, dict) else None
        if not isinstance(jobs, dict):
            return
        for job in jobs.values():
            steps = job.get("steps") if isinstance(job, dict) else None
            if not isinstance(steps, list):
                continue
            for step in steps:
                action = _normalize_step_uses(step)
                if action is None or action in self.policy_pinned_actions:
                    continue
                locked_ref = locked.get(locked_action_name(action))
                if locked_ref is None:
                    continue
                current = str(step["uses"]).split("@", 1)
                if len(current) == 2 and not _SHA40_REF_RE.match(current[1].strip()):
                    step["uses"] = f"{current[0].strip()}@{locked_ref}"

    @staticmethod
    def _insert_near(
        mapping: Any, key: str, value: Any, *, before: str | None = None, after: str | None = None
    ) -> None:
        """Insert `key` just before `before` or just after `after`, appending when neither key exists."""
        keys = list(mapping.keys())
        if before is not None and before in keys:
            pos = keys.index(before)
        elif after is not None and after in keys:
            pos = keys.index(after) + 1
        else:
            pos = len(keys)
        if isinstance(mapping, CommentedMap):
            mapping.insert(pos, key, value)
        else:
            mapping[key] = value

    def _reconcile_checkout_credentials(self, existing_step: Any, new_step: Any, job_id: str) -> Any:
        """Settle `persist-credentials` on a generated checkout step that replaces an existing one.

        An explicit value in the existing step is kept (a job that pushes needs `true`). Otherwise the
        generated `false` is added only with `harden`, so an existing workflow doesn't change silently.
        """
        if _normalize_step_uses(new_step) != "actions/checkout":
            return new_step
        new_with = new_step.get("with")
        if not isinstance(new_with, dict) or "persist-credentials" not in new_with:
            return new_step
        ex_with = existing_step.get("with") if isinstance(existing_step, dict) else None
        if isinstance(ex_with, dict) and "persist-credentials" in ex_with:
            kept = ex_with["persist-credentials"]
            if new_with["persist-credentials"] == kept:
                return new_step
            new_step, new_with = new_step.copy(), new_with.copy()
            new_with["persist-credentials"] = kept
            new_step["with"] = new_with
            return new_step
        if self.harden:
            label = str(new_step.get("name") or "actions/checkout")
            self.hardened.append(f"jobs.{job_id}.steps['{label}'].with.persist-credentials")
            return new_step
        new_step, new_with = new_step.copy(), new_with.copy()
        del new_with["persist-credentials"]
        if new_with:
            new_step["with"] = new_with
        else:
            del new_step["with"]
        return new_step

    @staticmethod
    def _carry_uses_eol_comment(existing_step: Any, new_step: Any) -> None:
        """Copy the inline comment on an existing `uses:` line (e.g. `# v10` after a SHA) to `new_step`."""
        if not isinstance(existing_step, CommentedMap) or not isinstance(new_step, CommentedMap):
            return
        entry = existing_step.ca.items.get("uses")
        token = entry[2] if entry and len(entry) > 2 else None
        value = getattr(token, "value", None)
        if not isinstance(value, str) or value.startswith("\n"):
            return
        first_line = value.split("\n", 1)[0].strip()
        if first_line.startswith("#") and not any(m in first_line for m in PRESERVE_MARKERS):
            new_step.ca.items.pop("uses", None)
            new_step.yaml_add_eol_comment(first_line, "uses")

    @staticmethod
    def _strip_parked_next_step_marker(step: Any) -> None:
        """
        Remove a full-line preserve directive that ruamel parked at the tail of `step`.

        That line was written above the *next* step. Left in place it is emitted again
        after this step wherever it lands, duplicating the re-attached directive or
        freezing whichever step follows it. The first line of a token on a plain scalar
        is an inline comment on that key and is kept.
        """
        node: Any = step
        while isinstance(node, (CommentedMap, CommentedSeq)) and len(node):
            if isinstance(node, CommentedMap):
                last_key: Any = list(node.keys())[-1]
            else:
                last_key = len(node) - 1
            tokens = node.ca.items.get(last_key) if node.ca and node.ca.items else None
            if tokens:
                value = node[last_key]
                first_line_inline = not isinstance(value, (LiteralScalarString, FoldedScalarString))
                for t_idx, token in enumerate(tokens):
                    val = getattr(token, "value", None)
                    if not val or not any(m in val for m in PRESERVE_MARKERS):
                        continue
                    lines = val.split("\n")
                    kept = [
                        line
                        for n, line in enumerate(lines)
                        if (n == 0 and first_line_inline and not val.startswith("\n"))
                        or not (line.strip().startswith("#") and any(m in line for m in PRESERVE_MARKERS))
                    ]
                    new_val = "\n".join(kept)
                    if not new_val.strip():
                        tokens[t_idx] = None
                    else:
                        token.value = new_val
            node = node[last_key]

    def _match_steps(self, existing_steps: list[Any], new_steps: list[Any]) -> tuple[dict[int, int], dict[int, int]]:
        """
        Match existing workflow steps to synthesized new steps 1-to-1
        by compound identity, uses action base, step name, or run command.
        """
        ex_sig = [(_normalize_step_uses(s), _normalize_step_name(s), _normalize_step_run(s)) for s in existing_steps]
        new_sig = [(_normalize_step_uses(s), _normalize_step_name(s), _normalize_step_run(s)) for s in new_steps]

        ex_to_new: dict[int, int] = {}
        new_to_ex: dict[int, int] = {}

        def _run_pass(predicate: Any) -> None:
            for i, es in enumerate(ex_sig):
                if i in ex_to_new:
                    continue
                for j, ns in enumerate(new_sig):
                    if j in new_to_ex:
                        continue
                    if predicate(es, ns):
                        ex_to_new[i] = j
                        new_to_ex[j] = i
                        break

        # Pass 1: exact compound identity (uses + name, or name + run)
        _run_pass(
            lambda e, n: (
                (e[0] is not None and e[0] == n[0] and e[1] is not None and e[1] == n[1])
                or (e[1] is not None and e[1] == n[1] and e[2] is not None and e[2] == n[2])
            )
        )
        # Pass 2: action repository match (handles @v3 -> @v4 and label changes)
        _run_pass(lambda e, n: e[0] is not None and e[0] == n[0])
        # Pass 3: step name match
        _run_pass(lambda e, n: e[1] is not None and e[1] == n[1])
        # Pass 4: run command match
        _run_pass(lambda e, n: e[2] is not None and e[2] == n[2])

        return ex_to_new, new_to_ex

    @staticmethod
    def _key_has_inline_preserve(mapping: Any, key: str) -> bool:
        """True if `key: value  # @heurix:preserve` marks this key on its own line."""
        ca = getattr(mapping, "ca", None)
        tokens = ca.items.get(key) if ca is not None else None
        if not tokens or len(tokens) < 3 or tokens[2] is None:
            return False
        # ruamel folds following full-line comments into the same token; only the
        # first line is the inline comment on this key.
        inline = str(getattr(tokens[2], "value", "")).split("\n", 1)[0]
        return any(m in inline for m in PRESERVE_MARKERS)

    @staticmethod
    def _plain(value: Any) -> Any:
        """Convert ruamel containers to plain Python values for comparison."""
        if isinstance(value, dict):
            return {str(k): SmartMerger._plain(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [SmartMerger._plain(v) for v in value]
        return value

    def _note_change(self, path: str, old: Any, new: Any) -> None:
        """Record that the merge replaces `old` with `new` at `path`; nothing when they are equal."""
        if self._plain(old) != self._plain(new):
            self.replaced.append(f"{path}: {_brief(old)} -> {_brief(new)}")

    def _sync_key(self, merged_job: Any, existing_job: Any, new_job: Any, key: str, job_id: str) -> None:
        """
        Take `key` from the synthesized job unless the user marked it preserved, or the existing
        value uses a matrix axis (`runs-on: ${{ matrix.os }}`) the generated value doesn't.
        """
        if key in existing_job and self._key_has_inline_preserve(existing_job, key):
            return
        if key in new_job:
            old_val = existing_job.get(key)
            new_val = new_job[key]
            if key in existing_job:
                if _drops_matrix_ref(old_val, new_val, self._axes):
                    return
                self._note_change(f"jobs.{job_id}.{key}", old_val, new_val)
            merged_job[key] = new_val
        elif key == "services" and key in merged_job:
            self.replaced.append(f"jobs.{job_id}.{key}: removed ({_brief(merged_job[key])})")
            merged_job.pop(key)

    def _merge_strategy(self, merged_job: Any, existing_job: Any, new_job: Any, job_id: str) -> None:
        """
        Update `strategy` without losing the user's part of it.

        Heurix owns the matrix axes it generates (`os` and the language version axis): they are
        updated to the generated values, or removed when the generated job has none. The user's
        own axes, `include` / `exclude` and other strategy keys are kept, and a strategy is removed
        only when no matrix is left in it. A matrix written as an expression
        (`${{ fromJSON(...) }}`) is kept as it is. Every replaced or removed value is listed.
        """
        if self._key_has_inline_preserve(existing_job, "strategy"):
            return
        ex_strat = merged_job.get("strategy")
        new_strat = new_job.get("strategy")
        if ex_strat is None:
            if new_strat is not None:
                self._insert_near(merged_job, "strategy", new_strat, before="steps")
            return
        ex_matrix = ex_strat.get("matrix") if isinstance(ex_strat, dict) else None
        if not isinstance(ex_strat, dict) or (ex_matrix is not None and not isinstance(ex_matrix, dict)):
            return
        new_strat = new_strat if isinstance(new_strat, dict) else {}
        new_matrix = new_strat.get("matrix")
        new_matrix = new_matrix if isinstance(new_matrix, dict) else {}

        merged_strat = ex_strat.copy()
        notes: list[str] = []
        for key, value in new_strat.items():
            if key == "matrix":
                continue
            if key in ex_strat and self._plain(ex_strat[key]) != self._plain(value):
                notes.append(f"jobs.{job_id}.strategy.{key}: {_brief(ex_strat[key])} -> {_brief(value)}")
            merged_strat[key] = value
        merged_matrix = ex_matrix.copy() if isinstance(ex_matrix, dict) else CommentedMap()
        for axis in list(merged_matrix):
            if axis in _GENERATED_MATRIX_AXES and axis not in new_matrix:
                notes.append(f"jobs.{job_id}.strategy.matrix.{axis}: removed ({_brief(merged_matrix[axis])})")
                del merged_matrix[axis]
        for axis, values in new_matrix.items():
            if axis in merged_matrix and self._plain(merged_matrix[axis]) != self._plain(values):
                notes.append(f"jobs.{job_id}.strategy.matrix.{axis}: {_brief(merged_matrix[axis])} -> {_brief(values)}")
            merged_matrix[axis] = values

        if merged_matrix:
            merged_strat["matrix"] = merged_matrix
        else:
            merged_strat.pop("matrix", None)
        if "matrix" not in merged_strat:
            # Without a matrix, `fail-fast` and `max-parallel` do nothing.
            self.replaced.append(f"jobs.{job_id}.strategy: removed ({_brief(ex_strat)})")
            del merged_job["strategy"]
            return
        self.replaced.extend(notes)
        merged_job["strategy"] = merged_strat

    def _merge_step(self, existing_step: Any, new_step: Any, job_id: str) -> Any:
        """
        The generated step that replaces a matched existing one, keeping what the user added.

        - `run` and `name`, and each `with` / `env` value, keep their existing value when it uses a
          matrix axis (`${{ matrix.node-version }}`) the generated value doesn't; the job's
          strategy is kept too, so those references stay valid.
        - Other changed or dropped `run`, `uses` action and `with` values are listed in
          `self.replaced`.
        - `env` entries the generated step doesn't set, and keys it never sets (`id`, `if`,
          `shell`, `continue-on-error`, `timeout-minutes`, `working-directory`), are carried over.
        """
        if not isinstance(existing_step, dict) or not isinstance(new_step, dict):
            return new_step
        step = new_step.copy()
        label = str(step.get("name") or step.get("uses") or _normalize_step_run(step) or "")
        path = f"jobs.{job_id}.steps['{label}']"

        for key in ("name", "run"):
            if key in existing_step and key in step and _drops_matrix_ref(existing_step[key], step[key], self._axes):
                step[key] = existing_step[key]
        old_run, new_run = _normalize_step_run(existing_step), _normalize_step_run(step)
        if old_run and new_run and old_run != new_run:
            self.replaced.append(f"{path}.run: '{old_run}' -> '{new_run}'")
        elif old_run and not new_run:
            self.replaced.append(f"{path}.run: removed ({_brief(old_run)})")

        old_action, new_action = _normalize_step_uses(existing_step), _normalize_step_uses(step)
        if old_action and new_action != old_action:
            replacement = f"'{step['uses']}'" if new_action else "removed"
            self.replaced.append(f"{path}.uses: '{existing_step['uses']}' -> {replacement}")
        if new_action not in self.policy_pinned_actions:
            kept_uses = _reconcile_action_ref(
                existing_step.get("uses"), step.get("uses"), self.locked_action_refs is not None
            )
            if kept_uses is not None:
                step["uses"] = kept_uses
                self._carry_uses_eol_comment(existing_step, step)
        step = self._reconcile_checkout_credentials(existing_step, step, job_id)

        for key in ("with", "env"):
            merged = self._merge_step_mapping(existing_step.get(key), step.get(key), f"{path}.{key}", key == "env")
            if merged is not None:
                step[key] = merged
            elif key in step and not step[key]:
                del step[key]

        for key, value in existing_step.items():
            if key in step or key in _GENERATED_STEP_KEYS:
                continue
            if key in ("id", "if") and isinstance(step, CommentedMap):
                self._insert_near(step, key, value, after="name")
            else:
                step[key] = value
        return step

    def _merge_step_mapping(self, existing: Any, new: Any, path: str, keep_extra: bool) -> Any:
        """
        Merge a step's `with` or `env` mapping. Returns None to drop the key.

        Generated values win, except an existing value that uses a matrix axis the generated one
        doesn't. Existing entries the generated step lacks are kept when `keep_extra` (`env`) or
        when they use a matrix axis, and listed as removed otherwise.
        """
        if not isinstance(existing, dict):
            return new
        merged = new.copy() if isinstance(new, dict) else CommentedMap()
        for key, value in existing.items():
            if key in merged:
                if _drops_matrix_ref(value, merged[key], self._axes):
                    merged[key] = value
                else:
                    self._note_change(f"{path}.{key}", value, merged[key])
            elif keep_extra or _drops_matrix_ref(value, None, self._axes):
                merged[key] = value
            else:
                self.replaced.append(f"{path}.{key}: removed ({_brief(value)})")
        return merged if merged else None

    def _merge_job(
        self, existing_job: Any, new_job: Any, raw_existing: str, job_id: str = "", *, browser_tests: bool = False
    ) -> Any:
        if not isinstance(existing_job, dict) or not isinstance(new_job, dict):
            return new_job

        merged_job = existing_job.copy()
        # Update strategy, runs-on, services, defaults and needs from new_job.
        # A trailing `# @heurix:preserve` on the key line keeps the user's value.
        self._merge_strategy(merged_job, existing_job, new_job, job_id)
        self._axes = _matrix_axes(merged_job)
        self._sync_key(merged_job, existing_job, new_job, "runs-on", job_id)
        if self.harden and "timeout-minutes" in new_job and "timeout-minutes" not in merged_job:
            self._insert_near(merged_job, "timeout-minutes", new_job["timeout-minutes"], after="runs-on")
            self.hardened.append(f"jobs.{job_id}.timeout-minutes")
        self._sync_key(merged_job, existing_job, new_job, "services", job_id)

        old_wd = _job_working_dir(existing_job)
        if "defaults" in new_job:
            new_defaults = new_job["defaults"]
            ex_defaults = merged_job.get("defaults")
            if isinstance(ex_defaults, (dict, CommentedMap)) and isinstance(new_defaults, (dict, CommentedMap)):
                merged_defaults = ex_defaults.copy()
                for k, v in new_defaults.items():
                    if (
                        k == "run"
                        and isinstance(merged_defaults.get("run"), (dict, CommentedMap))
                        and isinstance(v, (dict, CommentedMap))
                    ):
                        merged_run = merged_defaults["run"].copy()
                        merged_run.update(v)
                        merged_defaults["run"] = merged_run
                    else:
                        merged_defaults[k] = v
                merged_job["defaults"] = merged_defaults
            else:
                merged_job["defaults"] = new_defaults
        else:
            ex_defaults = merged_job.get("defaults")
            if isinstance(ex_defaults, (dict, CommentedMap)) and isinstance(
                ex_defaults.get("run"), (dict, CommentedMap)
            ):
                ex_run = ex_defaults["run"]
                if "working-directory" in ex_run:
                    merged_defaults = ex_defaults.copy()
                    merged_run = ex_run.copy()
                    merged_run.pop("working-directory", None)
                    if merged_run:
                        merged_defaults["run"] = merged_run
                    else:
                        merged_defaults.pop("run", None)
                    if merged_defaults:
                        merged_job["defaults"] = merged_defaults
                    else:
                        merged_job.pop("defaults", None)

        new_wd = _job_working_dir(merged_job)
        if old_wd != new_wd and "defaults" in existing_job:
            self.replaced.append(f"jobs.{job_id}.defaults.run.working-directory: '{old_wd}' -> '{new_wd}'")

        if "needs" in new_job and not self._key_has_inline_preserve(existing_job, "needs"):
            if "needs" in existing_job:
                self._note_change(f"jobs.{job_id}.needs", existing_job["needs"], new_job["needs"])
            merged_job["needs"] = new_job["needs"]

        # Steps merging
        if "steps" not in new_job and "steps" not in existing_job:
            return merged_job

        new_steps = list(new_job.get("steps") or [])
        existing_steps = list(existing_job.get("steps") or [])
        existing_seq = existing_job.get("steps")

        raw_lines = raw_existing.splitlines()
        classified = self._classify_preserved_steps(existing_seq, raw_lines) if existing_steps else None
        if classified is not None and len(classified) == len(existing_steps):
            ex_preserved = [preserved for preserved, _ in classified]
            ex_internal = [internal for _, internal in classified]
        else:
            # No source positions to read directives from: keep every existing step as written
            # rather than risk overwriting one the user preserved.
            ex_preserved = [True] * len(existing_steps)
            ex_internal = [True] * len(existing_steps)

        ex_to_new, new_to_ex = self._match_steps(existing_steps, new_steps)

        # Anchor unmatched existing steps (both @preserve and unmanaged) relative to the next matched step
        anchored_before: dict[int, list[int]] = {j: [] for j in range(len(new_steps))}
        trailing_existing: list[int] = []

        for idx in range(len(existing_steps)):
            if idx in ex_to_new:
                continue
            next_new_idx: int | None = None
            for k in range(idx + 1, len(existing_steps)):
                if k in ex_to_new:
                    next_new_idx = ex_to_new[k]
                    break
            if next_new_idx is not None:
                anchored_before[next_new_idx].append(idx)
            else:
                trailing_existing.append(idx)

        final_steps = CommentedSeq()
        preserve_comment_indices: list[int] = []
        # Comments written above each step (after the first, whose comments sit on the `steps:` key).
        # ruamel parks them at the tail of the previous step; they are moved back to their step below.
        step_comments: dict[int, tuple[CommentBlock, int]] = {}
        step_positions = self._step_positions(existing_seq) if existing_steps else None
        if step_positions is not None:
            for k in range(1, len(step_positions)):
                line_no, content_col = step_positions[k]
                block = _comment_block(raw_lines, line_no, content_col)
                if block:
                    step_comments[k] = (block, content_col)
        comment_at: dict[int, CommentBlock] = {}

        def _append_existing(ex_idx: int) -> None:
            step = existing_steps[ex_idx]
            reason = None if ex_idx in ex_to_new or ex_preserved[ex_idx] else _retired_generated_step_reason(step)
            if reason and _normalize_step_name(step) == "run tests (node)" and not browser_tests:
                reason = None
            if reason:
                self.retired.append(f"jobs.{job_id}.steps['{step.get('name')}']: removed ({reason})")
                return
            if ex_idx + 1 in step_comments:
                _strip_parked_comments(step, step_comments[ex_idx + 1][1])
            elif ex_idx < len(existing_steps) - 1:
                # The directive above the next step is re-attached below if that step is kept.
                self._strip_parked_next_step_marker(step)
            pos = len(final_steps)
            final_steps.append(step)
            if ex_idx in step_comments:
                comment_at[pos] = step_comments[ex_idx][0]
            elif ex_preserved[ex_idx] and not ex_internal[ex_idx]:
                preserve_comment_indices.append(pos)

        for j, new_step in enumerate(new_steps):
            for ex_idx in anchored_before[j]:
                _append_existing(ex_idx)

            if j in new_to_ex and ex_preserved[new_to_ex[j]]:
                # Preserve existing customized step rather than overwriting with synthesized step
                _append_existing(new_to_ex[j])
            else:
                if j in new_to_ex:
                    new_step = self._merge_step(existing_steps[new_to_ex[j]], new_step, job_id)
                    if new_to_ex[j] in step_comments:
                        comment_at[len(final_steps)] = step_comments[new_to_ex[j]][0]
                final_steps.append(new_step)

        for ex_idx in trailing_existing:
            _append_existing(ex_idx)

        # Re-attach the directive at the step's own indentation (the "- " column);
        # without `indent` ruamel writes it at column 0.
        dash_col = 0
        step_lc = getattr(existing_seq, "lc", None)
        if step_lc is not None and existing_steps:
            try:
                line_no, content_col = step_lc.item(0)
                dash = raw_lines[line_no].rfind("-", 0, content_col + 1)
                dash_col = dash if dash >= 0 else max(content_col - 2, 0)
            except Exception:
                dash_col = 0
        for pos in preserve_comment_indices:
            final_steps.yaml_set_comment_before_after_key(pos, before="@heurix:preserve", indent=dash_col)
        for pos, block in comment_at.items():
            _attach_comment_block(final_steps, pos, block)

        merged_job["steps"] = final_steps
        return merged_job
