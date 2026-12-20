"""
Modular detectors for Heurix.
"""

from __future__ import annotations

import configparser
import json
import posixpath
import re
import sys
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from heurix.core.context import MonorepoPackage, ProjectContext
from heurix.core.indexer import RepoIndexer
from heurix.core.monorepo import VENDORED_DIRS, discover_monorepo_topology
from heurix.core.policy import (
    _LANG_KEY_ALIASES,
    apply_policy_to_context,
    parse_heurix_policy,
)
from heurix.core.policy import (
    apply_language_version_policy as _apply_language_version_policy,
)
from heurix.core.policy import (
    normalize_string_list as _normalize_string_list,
)
from heurix.core.yamlstyle import prettier_double_quotes
from heurix.detectors.base import BaseDetector
from heurix.detectors.cloud_detector import CloudDetector
from heurix.detectors.cpp_detector import CppDetector
from heurix.detectors.docker_detector import DockerDetector
from heurix.detectors.env_detector import EnvDetector
from heurix.detectors.fullstack import detect_fullstack
from heurix.detectors.go_detector import GoDetector
from heurix.detectors.node_ci import existing_node_ci
from heurix.detectors.node_detector import NodeDetector
from heurix.detectors.python_detector import PythonDetector
from heurix.detectors.rust_detector import RustDetector
from heurix.detectors.service_reconciler import reconcile_services

__all__ = [
    "ALL_DETECTORS",
    # Policy helpers re-exported for backward compatibility.
    "_LANG_KEY_ALIASES",
    "_apply_language_version_policy",
    "_normalize_string_list",
    "analyze_repository",
]

ALL_DETECTORS: list[BaseDetector] = [
    PythonDetector(),
    NodeDetector(),
    RustDetector(),
    GoDetector(),
    CppDetector(),
    DockerDetector(),
    EnvDetector(),
    CloudDetector(),
]


def _git_dir(root: Path) -> Path | None:
    """The repository's git directory: `.git`, or for a worktree the main repository's."""
    dot_git = root / ".git"
    try:
        if dot_git.is_dir():
            return dot_git
        if not dot_git.is_file():
            return None
        line = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        if not line.startswith("gitdir:"):
            return None
        git_dir = (root / line[len("gitdir:") :].strip()).resolve()
        common = git_dir / "commondir"
        if common.is_file():
            git_dir = (git_dir / common.read_text(encoding="utf-8", errors="replace").strip()).resolve()
        return git_dir
    except OSError:
        return None


def stable_repo_name(root: Path) -> str:
    """
    The repository's name from its `origin` remote URL, or the checkout folder's name without one.

    Generated names (Kubernetes app and container names, deploy project IDs) come from it, so they
    stay the same in every clone, whatever its folder is called.
    """
    git_dir = _git_dir(root)
    if git_dir is not None:
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        try:
            parser.read(git_dir / "config", encoding="utf-8")
            url = parser.get('remote "origin"', "url", fallback="").strip()
        except (configparser.Error, OSError, UnicodeDecodeError):
            url = ""
        name = url.rstrip("/").replace(":", "/").rsplit("/", 1)[-1]
        name = name.removesuffix(".git")
        if name and name not in (".", ".."):
            return name
    return root.name


RENOVATE_CONFIG_FILES = (
    "renovate.json",
    "renovate.json5",
    ".github/renovate.json",
    ".github/renovate.json5",
    ".gitlab/renovate.json",
    ".gitlab/renovate.json5",
    ".renovaterc",
    ".renovaterc.json",
    ".renovaterc.json5",
)

# Root manifests of ecosystems Heurix doesn't generate CI for, so commands can name what they found.
UNSUPPORTED_MARKERS = (
    ("deno.json", "Deno"),
    ("deno.jsonc", "Deno"),
    ("pom.xml", "Java (Maven)"),
    ("build.gradle", "Java/Kotlin (Gradle)"),
    ("build.gradle.kts", "Kotlin (Gradle)"),
    ("Gemfile", "Ruby"),
    ("composer.json", "PHP"),
    ("mix.exs", "Elixir"),
    ("Package.swift", "Swift"),
    ("pubspec.yaml", "Dart"),
    ("build.sbt", "Scala"),
    ("stack.yaml", "Haskell"),
    ("dune-project", "OCaml"),
    ("build.zig", "Zig"),
)


def find_renovate_config(root: Path) -> str | None:
    """The repository's Renovate config file, or `package.json` when it holds a `renovate` key."""
    for name in RENOVATE_CONFIG_FILES:
        if (root / name).is_file():
            return name
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return "package.json" if isinstance(data, dict) and "renovate" in data else None


def _unsupported_markers(root: Path) -> list[str]:
    found = [f"{name} ({label})" for name, label in UNSUPPORTED_MARKERS if (root / name).is_file()]
    try:
        entries = sorted(p.name for p in root.iterdir() if p.is_file())
    except OSError:
        entries = []
    dotnet = [n for n in entries if n.endswith((".sln", ".slnx", ".csproj", ".fsproj"))]
    if dotnet:
        found.append(f"{dotnet[0]} (.NET)")
    return found


_K8S_KIND_RE = re.compile(
    r"^kind:\s*['\"]?(?:Deployment|StatefulSet|DaemonSet|ReplicaSet|Pod|CronJob|Job|Service|Ingress)['\"]?\s*$",
    re.MULTILINE,
)
_K8S_API_RE = re.compile(r"^apiVersion:\s*\S", re.MULTILINE)
# Manifests under these directories are test data or documentation, not the project's deployment.
_K8S_SAMPLE_DIRS = VENDORED_DIRS | frozenset(
    {"test", "tests", "testdata", "__tests__", "e2e", "fixtures", "fixture", "examples", "example", "docs", "doc"}
)
_COMPOSE_NAMES = frozenset({"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"})


def find_kubernetes_manifests(indexer: RepoIndexer, limit: int = 3) -> list[str]:
    """
    Kubernetes manifests, Helm charts or Kustomize overlays the repository already has, leaving
    out Heurix's own `k8s/` output, test data and examples. At most `limit` paths.
    """
    found: list[str] = []
    for path in sorted(indexer.files):
        name = posixpath.basename(path)
        if not name.endswith((".yml", ".yaml")) or name in _COMPOSE_NAMES:
            continue
        parts = path.split("/")
        if any(p.startswith(".") or p.lower() in _K8S_SAMPLE_DIRS for p in parts[:-1]):
            continue
        content = indexer.read_text(path) or ""
        if "Synthesized deterministically by Heurix" in content[:200]:
            continue
        is_chart = name == "Chart.yaml" and _K8S_API_RE.search(content)
        is_kustomize = name in ("kustomization.yaml", "kustomization.yml")
        if is_chart or is_kustomize or (_K8S_KIND_RE.search(content) and _K8S_API_RE.search(content)):
            found.append(path)
            if len(found) >= limit:
                break
    return found


K8S_NO_INTENT = "nothing in the repository asks for Kubernetes"


def _has_heurix_k8s_output(indexer: RepoIndexer) -> bool:
    """True when `k8s/` holds manifests an earlier `hx generate` wrote."""
    return any(
        path.startswith("k8s/")
        and path.endswith((".yml", ".yaml"))
        and "Synthesized deterministically by Heurix" in (indexer.read_text(path) or "")[:200]
        for path in indexer.files
    )


def _wants_k8s(indexer: RepoIndexer, context: ProjectContext) -> bool:
    """
    Whether the repository asks for Kubernetes: a [kubernetes] (or [k8s]) section or
    `[ci] include_k8s = true` in .heurix.toml, or `k8s/` manifests from an earlier run.
    """
    config = context.policy_config if isinstance(context.policy_config, dict) else {}
    if any(isinstance(config.get(key), dict) and config[key] for key in ("kubernetes", "k8s")):
        return True
    ci = config.get("ci")
    if isinstance(ci, dict) and ci.get("include_k8s") is True:
        return True
    return _has_heurix_k8s_output(indexer)


def _k8s_skip_reason(indexer: RepoIndexer, context: ProjectContext) -> str | None:
    """Why one generated Deployment wouldn't fit this repository, or None."""
    if not context.containers:
        return None
    existing = find_kubernetes_manifests(indexer)
    if existing:
        return f"the repository already has Kubernetes manifests ({', '.join(existing)})"
    image_dirs = sorted({posixpath.dirname(c.dockerfile_path) or "." for c in context.containers})
    if len(image_dirs) > 1:
        shown = ", ".join(f"{d}/" if d != "." else "the root" for d in image_dirs[:4])
        return f"it builds {len(image_dirs)} images ({shown}), and one Deployment can run only one of them"
    if not _wants_k8s(indexer, context):
        return K8S_NO_INTENT
    return None


def analyze_repository(root_dir: str | Path) -> ProjectContext:
    """
    Scans and analyzes repository, producing the ProjectContext IR.
    """
    root_path = Path(root_dir).resolve()
    indexer = RepoIndexer(root_path)

    repo_name = stable_repo_name(root_path)
    context = ProjectContext(
        repo_name=repo_name,
        repo_root=str(root_path),
        language_scores=indexer.compute_language_scores(),
    )
    context.add_explain(f"🔍 Scanning repository at {root_path} (indexed {len(indexer.files)} files)...")

    for detector in ALL_DETECTORS:
        if detector.detect(indexer):
            detector.analyze(indexer, context)

    # Reconcile monorepo topology deterministically across all detectors
    topology = discover_monorepo_topology(indexer)
    deduped_pkgs: dict[tuple[str, str], MonorepoPackage] = {}
    for pkg in context.monorepo_packages:
        pkg_key = (pkg.path, pkg.language.lower())
        if pkg_key not in deduped_pkgs:
            deduped_pkgs[pkg_key] = pkg
    context.monorepo_packages = [deduped_pkgs[k] for k in sorted(deduped_pkgs)]

    if (
        topology.is_monorepo
        or len(context.monorepo_packages) >= 2
        or (
            len(context.monorepo_packages) == 1
            and any(lang.working_dir == "." and lang.is_workspace_root is False for lang in context.languages)
        )
    ):
        context.is_monorepo = True

    # Load .heurix.toml policy configuration if present
    config_path = root_path / ".heurix.toml"
    if config_path.exists():
        try:
            raw_cfg = config_path.read_text(encoding="utf-8")
            config = tomllib.loads(raw_cfg)
            if not isinstance(config, dict):
                raise ValueError(".heurix.toml root must be a table")
            context.policy_config = config
            context.add_explain("Loaded configuration policy from .heurix.toml")

            policy, policy_warnings = parse_heurix_policy(config)
            for warning in policy_warnings:
                context.add_explain(warning)
            apply_policy_to_context(context, policy, raw_config=config)
        except Exception as e:
            context.policy_error = f"Failed to parse .heurix.toml: {e}"
            context.add_warning(f"{context.policy_error}. Policy overrides were NOT applied.")

    context.renovate_config = find_renovate_config(root_path)
    if context.renovate_config:
        context.add_explain(
            f"Renovate handles dependency updates ({context.renovate_config}), so dependabot.yml is left out"
        )
    context.unsupported_markers = _unsupported_markers(root_path)
    context.yaml_double_quotes = prettier_double_quotes(indexer)
    if context.yaml_double_quotes:
        context.add_explain(
            f"Prettier prefers double quotes here ({context.yaml_double_quotes}), so generated YAML uses them"
        )
    context.k8s_skip_reason = _k8s_skip_reason(indexer, context)
    if context.k8s_skip_reason:
        context.add_explain(
            f"Kubernetes manifests skipped: {context.k8s_skip_reason}. Add a [kubernetes] section to "
            ".heurix.toml to generate them anyway"
        )

    # Runs after policy so [services].exclude can target either a compose name
    # (e.g. "db") or a canonical name (e.g. "postgres") before duplicates merge.
    reconcile_services(context, indexer)
    detect_fullstack(indexer, context)
    context.existing_node_ci = existing_node_ci(indexer, context)

    return context
