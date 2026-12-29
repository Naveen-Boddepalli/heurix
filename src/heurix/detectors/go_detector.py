"""
Go Language Ecosystem Detector.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from heurix.core.context import LanguageContext, MonorepoPackage, ProjectContext
from heurix.core.indexer import RepoIndexer
from heurix.core.monorepo import discover_monorepo_topology, in_non_package_dir, parse_go_work
from heurix.detectors.base import BaseDetector


def _join(base_dir: str, fname: str) -> str:
    return fname if base_dir == "." else f"{base_dir}/{fname}"


_GOLANGCI_CONFIG_NAMES = (".golangci.yml", ".golangci.yaml", ".golangci.toml", ".golangci.json")
# A top-level `version: "2"` (YAML), the only place golangci-lint reads it.
_GOLANGCI_YAML_V2_RE = re.compile(r"""^version\s*:\s*["']?2["']?\s*(?:#.*)?$""", re.MULTILINE)


def _is_golangci_v2_config(path: str, content: str) -> bool:
    """
    golangci-lint v2 refuses a config without top-level `version: "2"`, and v1 can't read one
    that has it.
    """
    if path.endswith((".yml", ".yaml")):
        return bool(_GOLANGCI_YAML_V2_RE.search(content))
    data: Any
    try:
        data = json.loads(content) if path.endswith(".json") else tomllib.loads(content)
    except ValueError:
        return False
    return isinstance(data, dict) and str(data.get("version", "")).strip() == "2"


def _find_golangci_config(indexer: RepoIndexer, base_dir: str) -> str | None:
    """Nearest golangci-lint config in `base_dir` or a parent, as golangci-lint itself looks it up."""
    parts = [] if base_dir == "." else base_dir.split("/")
    for depth in range(len(parts), -1, -1):
        directory = "/".join(parts[:depth]) or "."
        for name in _GOLANGCI_CONFIG_NAMES:
            path = _join(directory, name)
            if indexer.has_file(path):
                return path
    return None


def _detect_golangci_lint(indexer: RepoIndexer, context: ProjectContext, base_dir: str, scope_label: str) -> str | None:
    """
    `golangci-lint run` when the module has a golangci-lint v2 config, otherwise None.

    Without a config, golangci-lint's default linters usually fail an unprepared codebase, and a
    v1-format config needs golangci-lint v1, whose last release can't type-check Go 1.25+ code.
    """
    config = _find_golangci_config(indexer, base_dir)
    if config is None:
        context.add_explain(
            f"No golangci-lint config{scope_label}; skipping the lint step (add .golangci.yml to enable it)"
        )
        return None
    if _is_golangci_v2_config(config, indexer.read_text(config) or ""):
        context.add_explain(f"Detected Linter{scope_label}: golangci-lint v2 (via {config})")
        return "golangci-lint run"
    context.add_explain(
        f"Skipping golangci-lint{scope_label}: {config} uses the v1 config format, which current golangci-lint "
        "can't read. Run 'golangci-lint migrate' to convert it, then re-run hx generate."
    )
    return None


def _loose_go_file(indexer: RepoIndexer, go_sub_dirs: Sequence[str]) -> str | None:
    """A Go source file outside every module, leaving out samples such as tests/data/main.go."""
    for go_file in indexer.find_files("*.go"):
        if any(go_file.startswith(f"{d}/") for d in go_sub_dirs):
            continue
        if not in_non_package_dir(go_file.split("/")[:-1]):
            return go_file
    return None


class GoDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "Go"

    def detect(self, indexer: RepoIndexer) -> bool:
        if indexer.has_file("go.mod") or indexer.has_file("go.work") or bool(indexer.find_files("*.go")):
            return True
        return bool(discover_monorepo_topology(indexer).packages_by_lang.get("go"))

    def _analyze_go_dir(
        self,
        indexer: RepoIndexer,
        context: ProjectContext,
        base_dir: str,
        *,
        default_version: str = "1.22",
        default_source: str = "default",
        add_language_ctx: bool = True,
        add_monorepo_pkg: bool = False,
        is_workspace_root: bool | None = None,
    ) -> LanguageContext:
        scope_label = f" in {base_dir}" if base_dir != "." else ""
        go_version = default_version
        version_source = default_source
        version_range: str | None = None

        go_mod_path = _join(base_dir, "go.mod")
        go_mod_content = ""
        if indexer.has_file(go_mod_path):
            go_mod_content = indexer.read_text(go_mod_path) or ""
            match = re.search(r"^go\s+([0-9]+(?:\.[0-9]+)?)", go_mod_content, re.MULTILINE)
            if match:
                go_version = match.group(1)
                version_source = "go.mod"
            # `toolchain go1.27.4` names the Go release the module is built with; the `go` line
            # is only the minimum, so any release from it on satisfies the module.
            toolchain = re.search(r"^toolchain\s+go([0-9]+\.[0-9]+(?:\.[0-9]+)?)\s*$", go_mod_content, re.MULTILINE)
            if toolchain:
                version_range = f">={go_version}" if match else None
                go_version = toolchain.group(1)
                version_source = "go.mod (toolchain)"

        context.add_explain(f"Detected Go version{scope_label}: {go_version} (via {version_source})")

        framework: str | None = None
        if "github.com/gin-gonic/gin" in go_mod_content:
            framework = "Gin"
        elif "github.com/labstack/echo" in go_mod_content:
            framework = "Echo"
        elif "github.com/gofiber/fiber" in go_mod_content:
            framework = "Fiber"

        if framework:
            context.add_explain(f"Detected Framework{scope_label}: {framework}")

        go_sum_path = _join(base_dir, "go.sum")
        cache_dependency_path = go_sum_path if indexer.has_file(go_sum_path) else None
        lint_cmd = _detect_golangci_lint(indexer, context, base_dir, scope_label)

        lang_ctx = LanguageContext(
            language="go",
            runtime_version=go_version,
            version_source=version_source,
            version_range=version_range,
            package_manager="gomod",
            install_cmd="go mod download",
            build_cmd="go build -v ./...",
            test_cmd="go test -v -race ./...",
            lint_cmd=lint_cmd,
            working_dir=base_dir,
            framework=framework,
            confidence=0.95,
            cache_dependency_path=cache_dependency_path,
            is_workspace_root=is_workspace_root,
        )

        if add_language_ctx:
            context.languages.append(lang_ctx)

        if add_monorepo_pkg:
            context.monorepo_packages.append(
                MonorepoPackage(
                    name=base_dir,
                    path=base_dir,
                    language="go",
                    package_manager="gomod",
                    runtime_version=go_version,
                    version_source=version_source,
                    version_range=version_range,
                    install_cmd="go mod download",
                    build_cmd="go build -v ./...",
                    test_cmd="go test -v -race ./...",
                    lint_cmd=lint_cmd,
                    framework=framework,
                    cache_dependency_path=cache_dependency_path,
                )
            )

        return lang_ctx

    def analyze(self, indexer: RepoIndexer, context: ProjectContext) -> None:
        context.add_explain("Analyzing Go ecosystem...")

        topo = discover_monorepo_topology(indexer)
        go_sub_dirs = topo.packages_by_lang.get("go", [])
        if topo.is_monorepo:
            context.is_monorepo = True

        if indexer.has_file("go.work"):
            context.is_monorepo = True
            work_content = indexer.read_text("go.work") or ""
            work_dirs = parse_go_work(work_content)
            work_version = "1.22"
            work_source = "default"
            work_match = re.search(r"^go\s+([0-9]+(?:\.[0-9]+)?)", work_content, re.MULTILINE)
            if work_match:
                work_version = work_match.group(1)
                work_source = "go.work"

            context.add_explain(f"Detected Go workspace (go.work) with {len(work_dirs)} use directive(s)")

            root_is_active = indexer.has_file("go.mod") and ("." in work_dirs or not go_sub_dirs)
            if root_is_active:
                self._analyze_go_dir(
                    indexer,
                    context,
                    ".",
                    default_version=work_version,
                    default_source=work_source,
                    add_language_ctx=True,
                    add_monorepo_pkg=False,
                    is_workspace_root=False,
                )
            else:
                context.add_explain(f"Detected Go version: {work_version} (via {work_source})")
                context.languages.append(
                    LanguageContext(
                        language="go",
                        runtime_version=work_version,
                        version_source=work_source,
                        package_manager="gomod",
                        install_cmd="go mod download",
                        build_cmd="go build -v ./...",
                        test_cmd="go test -v -race ./...",
                        lint_cmd=_detect_golangci_lint(indexer, context, ".", ""),
                        working_dir=".",
                        confidence=0.95,
                        is_workspace_root=bool(go_sub_dirs),
                    )
                )

            for sub_dir in go_sub_dirs:
                self._analyze_go_dir(
                    indexer,
                    context,
                    sub_dir,
                    default_version=work_version,
                    default_source=work_source,
                    add_language_ctx=False,
                    add_monorepo_pkg=True,
                )
            return

        # Go commands need a module: without go.mod, `go mod download` fails on its first run.
        if indexer.has_file("go.mod"):
            self._analyze_go_dir(
                indexer,
                context,
                ".",
                add_language_ctx=True,
                add_monorepo_pkg=False,
                is_workspace_root=False,
            )
            for sub_dir in go_sub_dirs:
                self._analyze_go_dir(
                    indexer,
                    context,
                    sub_dir,
                    add_language_ctx=False,
                    add_monorepo_pkg=True,
                )
        else:
            loose = _loose_go_file(indexer, go_sub_dirs)
            if loose:
                context.add_warning(
                    f"{loose} is not in a Go module, so it gets no CI job. Run 'go mod init' to add one."
                )
            for idx, sub_dir in enumerate(go_sub_dirs):
                self._analyze_go_dir(
                    indexer,
                    context,
                    sub_dir,
                    add_language_ctx=(idx == 0),
                    add_monorepo_pkg=True,
                    is_workspace_root=None,
                )
