"""
Quote style for the YAML Heurix writes, so a repository's own formatter accepts it.

ruamel.yaml quotes a scalar only when it must (`'3.12'`, `'9'`) and uses single quotes. Prettier
formats YAML too, and unless its config sets `singleQuote: true` it rewrites those as `"3.12"`,
so a repository whose lint or test step runs `prettier --check .` fails on Heurix's own files
(Vercel Commerce: `.github/workflows/ci.yml`).
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from heurix.core.indexer import RepoIndexer

_DATA_CONFIGS = (
    ".prettierrc",
    ".prettierrc.json",
    ".prettierrc.json5",
    ".prettierrc.yaml",
    ".prettierrc.yml",
    ".prettierrc.toml",
)
_JS_CONFIGS = tuple(
    f"{stem}.{ext}" for stem in (".prettierrc", "prettier.config") for ext in ("js", "cjs", "mjs", "ts", "cts", "mts")
)
_JS_SINGLE_QUOTE_RE = re.compile(r"\bsingleQuote\s*:\s*(true|false)\b")
_YAML_FILE_RE = re.compile(r"\bya?ml\b|\*\.\{[^}]*\bya?ml\b", re.IGNORECASE)


def _single_quote(config: dict[str, Any]) -> bool:
    """`singleQuote` for YAML files: a matching `overrides` entry wins over the top level."""
    value = config.get("singleQuote") is True
    overrides = config.get("overrides")
    for override in overrides if isinstance(overrides, list) else ():
        if not isinstance(override, dict):
            continue
        files = override.get("files")
        patterns = files if isinstance(files, list) else [files]
        options = override.get("options")
        if (
            isinstance(options, dict)
            and "singleQuote" in options
            and any(isinstance(p, str) and _YAML_FILE_RE.search(p) for p in patterns)
        ):
            value = options["singleQuote"] is True
    return value


def _load_data_config(path: str, text: str) -> Any:
    if path.endswith(".toml"):
        return tomllib.loads(text)
    if path.endswith(".json5"):
        return None  # comments and unquoted keys: not worth guessing
    try:
        return json.loads(text)
    except ValueError:
        return YAML(typ="safe").load(text)


def prettier_double_quotes(indexer: RepoIndexer) -> str | None:
    """
    The Prettier config (or `package.json`) that makes Prettier prefer double quotes in YAML, or
    None when the repository doesn't use Prettier, sets `singleQuote: true`, or has a config
    Heurix can't read (a shared config, or a JS config that doesn't set `singleQuote` itself).
    """
    pkg: dict[str, Any] = {}
    try:
        loaded = json.loads(indexer.read_text("package.json") or "{}")
        pkg = loaded if isinstance(loaded, dict) else {}
    except ValueError:
        pass

    for path in _DATA_CONFIGS:
        if indexer.has_file(path):
            try:
                config = _load_data_config(path, indexer.read_text(path) or "")
            except (ValueError, YAMLError):
                return None
            if isinstance(config, dict):
                return None if _single_quote(config) else path
            return None  # a shared config's name, or unreadable
    for path in _JS_CONFIGS:
        if indexer.has_file(path):
            values = _JS_SINGLE_QUOTE_RE.findall(indexer.read_text(path) or "")
            return None if not values or "true" in values else path
    if "prettier" in pkg:
        config = pkg["prettier"]
        return None if not isinstance(config, dict) or _single_quote(config) else "package.json"
    deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
    return "package.json" if "prettier" in deps else None


# A block scalar's header (`run: |`, `- >-`): the lines indented under it are its text.
_BLOCK_HEADER_RE = re.compile(r"""^(\s*)(?:-\s+)*(?:[^#'"\s][^#]*?:\s+|-\s*)?[|>][-+0-9]*\s*(?:#.*)?$""")
# A whole value in single quotes, after an optional plain key, with no characters that would
# need escaping in double quotes (Prettier keeps single quotes for those).
_QUOTED_VALUE_RE = re.compile(
    r"""^(?P<pre>\s*(?:-\s+)*(?:[^\s#'"\[{][^#'"]*?:\s+)?)'(?P<val>[^'"\\]*)'(?P<post>\s*(?:\s#.*)?)$"""
)
_QUOTED_KEY_RE = re.compile(r"""^(?P<pre>\s*(?:-\s+)*)'(?P<key>[^'"\\:]*)'(?P<post>:(?:\s.*)?)$""")
_FLOW_ITEM_RE = re.compile(r"""(?<=[\[,])(\s*)'([^'"\\]*)'(?=\s*[,\]])""")
_FLOW_VALUE_RE = re.compile(
    r"""^(?P<pre>\s*(?:-\s+)*(?:[^\s#'"\[{][^#'"]*?:\s+)?)(?P<flow>\[[^\]#]*\])(?P<post>\s*(?:\s#.*)?)$"""
)


def prefer_double_quotes(text: str, keep: frozenset[str] = frozenset()) -> str:
    """
    Rewrite single-quoted YAML scalars as Prettier does when it prefers double quotes. Lines in
    `keep` (the user's own, when merging into their file) are left as they are.
    """
    out: list[str] = []
    block_indent: int | None = None
    for line in text.split("\n"):
        indent = len(line) - len(line.lstrip(" "))
        if block_indent is not None:
            if not line.strip() or indent > block_indent:
                out.append(line)
                continue
            block_indent = None
        if line.lstrip().startswith("#") or line in keep:
            out.append(line)
            if _BLOCK_HEADER_RE.match(line):
                block_indent = indent
            continue
        if _BLOCK_HEADER_RE.match(line):
            block_indent = indent
            out.append(line)
            continue
        if m := _QUOTED_KEY_RE.match(line):
            line = f'{m["pre"]}"{m["key"]}"{m["post"]}'
            # The value after a converted key is handled by the patterns below.
        if m := _QUOTED_VALUE_RE.match(line):
            line = f'{m["pre"]}"{m["val"]}"{m["post"]}'
        elif m := _FLOW_VALUE_RE.match(line):
            flow = _FLOW_ITEM_RE.sub(lambda f: f'{f[1]}"{f[2]}"', m["flow"])
            line = f"{m['pre']}{flow}{m['post']}"
        out.append(line)
    return "\n".join(out)
