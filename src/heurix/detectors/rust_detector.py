"""
Rust Language and Cargo Ecosystem Detector.
"""

from __future__ import annotations

import re
import sys
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from heurix.core.context import LanguageContext, MonorepoPackage, ProjectContext
from heurix.core.indexer import RepoIndexer
from heurix.core.monorepo import discover_monorepo_topology, parse_cargo_workspace
from heurix.detectors.base import BaseDetector


def _join(base_dir: str, fname: str) -> str:
    return fname if base_dir == "." else f"{base_dir}/{fname}"


def _cargo_framework(cargo_content: str) -> str | None:
    if "actix-web" in cargo_content:
        return "Actix-Web"
    if "axum" in cargo_content:
        return "Axum"
    if "rocket" in cargo_content:
        return "Rocket"
    return None


# The lint step Heurix itself generates: it isn't evidence that the project runs clippy.
_GENERATED_LINT_STEP = "lint code (rust)"
_CLIPPY_CONFIG_NAMES = ("clippy.toml", ".clippy.toml")
_CLIPPY_LINTS_RE = re.compile(r"^\s*\[(?:workspace\.)?lints\.clippy\]", re.MULTILINE)
_CLIPPY_WORD_RE = re.compile(r"\bclippy\b")


def _workflow_steps(doc: Any) -> list[dict[str, Any]]:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    steps: list[dict[str, Any]] = []
    for job in jobs.values() if isinstance(jobs, dict) else ():
        job_steps = job.get("steps") if isinstance(job, dict) else None
        if isinstance(job_steps, list):
            steps.extend(step for step in job_steps if isinstance(step, dict))
    return steps


def _ci_runs_clippy(indexer: RepoIndexer) -> str | None:
    """The first workflow with a step that runs clippy, other than the lint step Heurix generates."""
    yaml = YAML(typ="safe")
    for path in indexer.files:
        if not path.startswith(".github/workflows/") or not path.endswith((".yml", ".yaml")):
            continue
        text = indexer.read_text(path) or ""
        if "clippy" not in text:
            continue
        try:
            doc = yaml.load(text)
        except YAMLError:
            continue
        for step in _workflow_steps(doc):
            if str(step.get("name", "")).strip().lower() == _GENERATED_LINT_STEP:
                continue
            if any(_CLIPPY_WORD_RE.search(str(step.get(key, ""))) for key in ("run", "uses")):
                return path
    return None


def _clippy_config(indexer: RepoIndexer, base_dir: str) -> str | None:
    """
    A clippy config or a `[lints.clippy]` / `[workspace.lints.clippy]` table in `base_dir`'s
    Cargo.toml or the root's, where clippy and Cargo look for them.
    """
    dirs = [base_dir] if base_dir == "." else [base_dir, "."]
    for directory in dirs:
        for name in _CLIPPY_CONFIG_NAMES:
            path = _join(directory, name)
            if indexer.has_file(path):
                return path
    for directory in dirs:
        manifest = _join(directory, "Cargo.toml")
        if _CLIPPY_LINTS_RE.search(indexer.read_text(manifest) or ""):
            return f"[lints.clippy] in {manifest}"
    return None


def _clippy_lint_cmd(
    indexer: RepoIndexer,
    context: ProjectContext,
    base_dir: str,
    ci_clippy: str | None,
    cmd: str,
    *,
    explain: bool = True,
) -> str | None:
    """
    `cmd` (clippy with `-D warnings`) when the project shows it keeps clippy clean, otherwise None.

    Every Rust release adds lints, so `-D warnings` fails a project that never runs clippy as soon
    as a new stable toolchain comes out (ripgrep: 9 errors from Rust 1.100).
    """
    scope_label = f" in {base_dir}" if base_dir != "." else ""
    source = ci_clippy or _clippy_config(indexer, base_dir)
    if not explain:
        return cmd if source else None
    if source:
        context.add_explain(f"Detected Linter{scope_label}: clippy (via {source})")
        return cmd
    context.add_explain(
        f"Skipping clippy{scope_label}: the project doesn't run it in CI and has no clippy.toml or "
        "[lints.clippy], so new lints in each Rust release would fail the job. Add one to enable it."
    )
    return None


class RustDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "Rust"

    def detect(self, indexer: RepoIndexer) -> bool:
        if (
            indexer.has_file("Cargo.toml")
            or indexer.has_file("rust-toolchain.toml")
            or indexer.has_file("rust-toolchain")
        ):
            return True
        return bool(discover_monorepo_topology(indexer).packages_by_lang.get("rust"))

    def _analyze_rust_dir(
        self,
        indexer: RepoIndexer,
        context: ProjectContext,
        base_dir: str,
        default_version: str = "stable",
        default_source: str = "default",
        *,
        add_language_ctx: bool = True,
        add_monorepo_pkg: bool = False,
        is_workspace_root: bool | None = None,
        root_lockfile: str | None = None,
        ci_clippy: str | None = None,
        explain_lint: bool = True,
    ) -> LanguageContext:
        scope_label = f" in {base_dir}" if base_dir != "." else ""
        rust_version = "stable"
        version_source = "default"

        toolchain_toml = _join(base_dir, "rust-toolchain.toml")
        toolchain_txt = _join(base_dir, "rust-toolchain")
        if indexer.has_file(toolchain_toml):
            content = indexer.read_text(toolchain_toml) or ""
            try:
                data = tomllib.loads(content)
                ch = data.get("toolchain", {}).get("channel") if isinstance(data, dict) else None
                if ch:
                    rust_version = str(ch)
                    version_source = "rust-toolchain.toml"
            except Exception:
                pass
        elif indexer.has_file(toolchain_txt):
            val = (indexer.read_text(toolchain_txt) or "").strip()
            if val:
                rust_version = val
                version_source = "rust-toolchain"

        if version_source == "default" and base_dir != "." and default_source != "default":
            rust_version = default_version
            version_source = default_source

        context.add_explain(f"Detected Rust toolchain{scope_label}: {rust_version} (via {version_source})")

        cargo_path = _join(base_dir, "Cargo.toml")
        cargo_content = indexer.read_text(cargo_path) or ""
        framework = _cargo_framework(cargo_content)

        if framework:
            context.add_explain(f"Detected Framework{scope_label}: {framework}")

        cargo_lock = _join(base_dir, "Cargo.lock")
        cache_dependency_path: str | None = None
        if indexer.has_file(cargo_lock):
            cache_dependency_path = cargo_lock
        elif base_dir != "." and root_lockfile is not None:
            cache_dependency_path = root_lockfile

        lint_cmd = _clippy_lint_cmd(
            indexer, context, base_dir, ci_clippy, "cargo clippy -- -D warnings", explain=explain_lint
        )

        lang_ctx = LanguageContext(
            language="rust",
            runtime_version=rust_version,
            version_source=version_source,
            package_manager="cargo",
            install_cmd="cargo fetch",
            build_cmd="cargo build --release",
            test_cmd="cargo test --verbose",
            lint_cmd=lint_cmd,
            working_dir=base_dir,
            framework=framework,
            confidence=0.98,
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
                    language="rust",
                    package_manager="cargo",
                    runtime_version=rust_version,
                    version_source=version_source,
                    install_cmd="cargo fetch",
                    build_cmd="cargo build --release",
                    test_cmd="cargo test --verbose",
                    lint_cmd=lint_cmd,
                    framework=framework,
                    cache_dependency_path=cache_dependency_path,
                )
            )

        return lang_ctx

    def _analyze_cargo_workspace(
        self,
        indexer: RepoIndexer,
        context: ProjectContext,
        member_dirs: list[str],
        root_lockfile: str | None,
        ci_clippy: str | None,
    ) -> None:
        """
        One unit for the whole Cargo workspace, run from the root.

        Cargo builds every member against one lockfile and one target/ directory,
        so a job per crate compiles the shared dependencies again in each job.
        `--workspace` tests and lints every member (and a root package) in one
        pass; `cargo test` already compiles the code, so there is no separate
        release build.
        """
        _, _, has_package = parse_cargo_workspace(indexer.read_text("Cargo.toml") or "")
        root_ctx = self._analyze_rust_dir(
            indexer,
            context,
            ".",
            add_language_ctx=False,
            add_monorepo_pkg=False,
            root_lockfile=root_lockfile,
            explain_lint=False,
        )
        framework = root_ctx.framework
        for member in member_dirs:
            pkg_count = len(context.monorepo_packages)
            member_ctx = self._analyze_rust_dir(
                indexer,
                context,
                member,
                default_version=root_ctx.runtime_version,
                default_source=root_ctx.version_source,
                add_language_ctx=False,
                add_monorepo_pkg=True,
                root_lockfile=root_lockfile,
                explain_lint=False,
            )
            for pkg in context.monorepo_packages[pkg_count:]:
                pkg.in_root_job = True
                # rustup reads the toolchain file of the directory cargo runs in, and the root job
                # runs from the root, so a member's own rust-toolchain file isn't used there.
                if (pkg.runtime_version, pkg.version_source) != (root_ctx.runtime_version, root_ctx.version_source):
                    context.add_explain(
                        f"{member}: its {pkg.version_source} ({pkg.runtime_version}) doesn't apply to "
                        f"`cargo --workspace` run from the root, which uses {root_ctx.runtime_version}"
                    )
                    pkg.runtime_version = root_ctx.runtime_version
                    pkg.version_source = root_ctx.version_source
            framework = framework or member_ctx.framework
        lint_cmd = _clippy_lint_cmd(
            indexer, context, ".", ci_clippy, "cargo clippy --workspace --all-targets -- -D warnings"
        )
        context.add_explain(
            f"Cargo workspace with {len(member_dirs)} member crate(s): one job runs "
            + ("`cargo test --workspace` and `cargo clippy --workspace`" if lint_cmd else "`cargo test --workspace`")
            + " from the root"
        )
        context.languages.append(
            root_ctx.model_copy(
                update={
                    "build_cmd": None,
                    "test_cmd": "cargo test --workspace --verbose",
                    "lint_cmd": lint_cmd,
                    "framework": framework,
                    # A virtual manifest has no code of its own, so `hx check` checks the members.
                    "is_workspace_root": not has_package,
                    "runs_workspace": True,
                }
            )
        )

    def analyze(self, indexer: RepoIndexer, context: ProjectContext) -> None:
        context.add_explain("Analyzing Rust ecosystem...")

        topo = discover_monorepo_topology(indexer)
        rust_sub_dirs = topo.packages_by_lang.get("rust", [])
        if topo.is_monorepo:
            context.is_monorepo = True

        root_lockfile = "Cargo.lock" if indexer.has_file("Cargo.lock") else None
        ci_clippy = _ci_runs_clippy(indexer)

        if indexer.has_file("Cargo.toml"):
            cargo_raw = indexer.read_text("Cargo.toml") or ""
            members, exclude, _ = parse_cargo_workspace(cargo_raw)
            is_cargo_ws = "cargo" in topo.workspace_kinds or bool(members or exclude)
            if is_cargo_ws:
                context.is_monorepo = True
                context.cargo_workspace = True
                context.add_explain("Detected Rust Cargo Workspace in Cargo.toml")

            if is_cargo_ws and rust_sub_dirs:
                self._analyze_cargo_workspace(indexer, context, rust_sub_dirs, root_lockfile, ci_clippy)
                return
            root_ctx = self._analyze_rust_dir(
                indexer,
                context,
                ".",
                add_language_ctx=True,
                add_monorepo_pkg=False,
                is_workspace_root=False,
                root_lockfile=root_lockfile,
                ci_clippy=ci_clippy,
            )

            for sub_dir in rust_sub_dirs:
                self._analyze_rust_dir(
                    indexer,
                    context,
                    sub_dir,
                    default_version=root_ctx.runtime_version,
                    default_source=root_ctx.version_source,
                    add_language_ctx=False,
                    add_monorepo_pkg=True,
                    root_lockfile=root_lockfile,
                    ci_clippy=ci_clippy,
                )
            return

        # No root Cargo.toml: check optional root toolchain file alongside sub-crates or standalone toolchain
        default_version = "stable"
        default_source = "default"
        if indexer.has_file("rust-toolchain.toml") or indexer.has_file("rust-toolchain"):
            if not rust_sub_dirs:
                self._analyze_rust_dir(
                    indexer,
                    context,
                    ".",
                    add_language_ctx=True,
                    add_monorepo_pkg=False,
                    is_workspace_root=False,
                    root_lockfile=root_lockfile,
                    ci_clippy=ci_clippy,
                )
                return
            probe = self._analyze_rust_dir(
                indexer,
                context,
                ".",
                add_language_ctx=False,
                add_monorepo_pkg=False,
                explain_lint=False,
            )
            default_version = probe.runtime_version
            default_source = probe.version_source

        for idx, sub_dir in enumerate(rust_sub_dirs):
            self._analyze_rust_dir(
                indexer,
                context,
                sub_dir,
                default_version=default_version,
                default_source=default_source,
                add_language_ctx=(idx == 0),
                add_monorepo_pkg=True,
                is_workspace_root=None,
                root_lockfile=root_lockfile,
                ci_clippy=ci_clippy,
            )
