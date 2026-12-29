"""
Intermediate Representation (IR) Models for Heurix.
Generators never read the filesystem directly; they only read ProjectContext.
"""

from __future__ import annotations

from typing import Any

from heurix.core.model import Field, Model, model_validator


class ServiceRequirement(Model):
    name: str  # e.g. "postgres", "redis", "mongodb"
    image: str  # e.g. "postgres:16-alpine"
    ports: list[int] = Field(default_factory=list)  # e.g. [5432]
    env: dict[str, str] = Field(default_factory=dict)
    source_file: str = ""  # e.g. "docker-compose.yml" or "pyproject.toml"
    package_path: str | None = None  # None = root/global; e.g. "services/api"
    # Compose services only: for each built service that depends on this one, the directories
    # its code may live in, most specific first (Dockerfile directory, then build context).
    # Jobs for those directories get the service; empty means no dependents are known.
    consumer_dirs: list[list[str]] = Field(default_factory=list)


class LanguageContext(Model):
    language: str  # "python", "node", "rust", "go", "cpp"
    runtime_version: str  # "3.12", "20.x", "1.78"
    version_source: str  # ".python-version", "pyproject.toml", ".nvmrc"
    # The range the version came from (`engines.node`, `requires-python`), when it came from one.
    version_range: str | None = None
    package_manager: str  # "uv", "poetry", "npm", "pnpm", "yarn", "bun", "cargo", "gomod", "cmake"
    install_cmd: str
    build_cmd: str | None = None
    test_cmd: str | None = None
    lint_cmd: str | None = None
    unit_test_runner: str | None = None
    e2e_test_runner: str | None = None
    e2e_cmd: str | None = None
    # Browsers the Playwright tests launch ("chromium", "firefox", "webkit", "chrome", "msedge", ...);
    # empty when unknown, which installs every default browser.
    playwright_browsers: list[str] = Field(default_factory=list)
    # Browsers the unit tests launch through Vitest's browser mode; None when they launch none, and
    # empty when they do but nothing names a browser.
    unit_test_browsers: list[str] | None = None
    working_dir: str = "."
    framework: str | None = None
    confidence: float = 1.0
    matrix_versions: list[str] = Field(default_factory=list)
    cache_dependency_path: str | None = None
    # package.json declaring an exact `packageManager` (e.g. "pnpm@9.12.0"), if any
    package_manager_spec_file: str | None = None
    # `packageManager` pins Yarn 2+, which the runner's Yarn 1 refuses to stand in for
    needs_corepack: bool = False
    is_workspace_root: bool | None = None
    # Runtimes the package's scripts call that its package manager doesn't set up, as runtime ->
    # version file ("" for none): Hono's bun adapter runs `bun test` from a pnpm workspace.
    extra_runtimes: dict[str, str] = Field(default_factory=dict)
    # True when this root's commands run every workspace member (`cargo test --workspace`,
    # `pnpm -r test`): CI gets one job here, and the members marked `in_root_job` get none.
    runs_workspace: bool = False


class ContainerContext(Model):
    dockerfile_path: str
    exposed_ports: list[int] = Field(default_factory=list)
    base_image: str = ""
    has_healthcheck: bool = False
    build_target: str | None = None
    # The final stage's `USER` ("1000", "1000:1000", "node"), or None when it never sets one (root).
    user: str | None = None


class DeploymentTarget(Model):
    platform: str  # "vercel", "firebase", etc.
    config_file: str  # "vercel.json", "firebase.json", etc.
    project_id: str | None = None
    features: list[str] = Field(default_factory=list)  # e.g. ["hosting", "functions", "firestore"]
    deploy_cmd: str | None = None
    preview_deploy_cmd: str | None = None
    required_secrets: list[str] = Field(default_factory=list)


class MonorepoPackage(Model):
    name: str
    path: str
    language: str
    package_manager: str
    runtime_version: str = ""
    version_source: str = ""
    version_range: str | None = None
    install_cmd: str | None = None
    build_cmd: str | None = None
    test_cmd: str | None = None
    lint_cmd: str | None = None
    unit_test_runner: str | None = None
    e2e_test_runner: str | None = None
    e2e_cmd: str | None = None
    playwright_browsers: list[str] = Field(default_factory=list)
    unit_test_browsers: list[str] | None = None  # see LanguageContext
    framework: str | None = None
    cache_dependency_path: str | None = None
    package_manager_spec_file: str | None = None
    needs_corepack: bool = False
    matrix_versions: list[str] = Field(default_factory=list)
    extra_runtimes: dict[str, str] = Field(default_factory=dict)  # see LanguageContext
    # Builds the workspace packages this one imports (`pnpm --filter "pkg^..." run build`), whose
    # entry points are usually build output such as dist/; runs after the install step.
    deps_build_cmd: str | None = None
    # Tested by the workspace root's job (see LanguageContext.runs_workspace) rather than a job
    # of its own. `hx check` still checks that some job covers it.
    in_root_job: bool = False


class ProjectContext(Model):
    repo_name: str
    repo_root: str
    is_monorepo: bool = False
    monorepo_packages: list[MonorepoPackage] = Field(default_factory=list)
    languages: list[LanguageContext] = Field(default_factory=list)
    services: list[ServiceRequirement] = Field(default_factory=list)
    containers: list[ContainerContext] = Field(default_factory=list)
    deployment_targets: list[DeploymentTarget] = Field(default_factory=list)
    test_secrets: list[str] = Field(default_factory=list)
    deployment_secrets: list[str] = Field(default_factory=list)
    required_secrets: list[str] = Field(default_factory=list)
    env_vars: dict[str, str] = Field(default_factory=dict)
    language_scores: dict[str, int] = Field(default_factory=dict)
    explain_log: list[str] = Field(default_factory=list)
    # Problems the user should fix (unparseable manifests, invalid policy); shown by every command.
    warnings: list[str] = Field(default_factory=list)
    policy_error: str | None = None
    confidence: float = 1.0
    runner: str = "ubuntu-latest"
    matrix_os: list[str] = Field(default_factory=list)
    build_frontend_for_backend: bool = False
    backend_prestart: bool = False
    compose_playwright: bool = False
    split_e2e_jobs: bool | None = None
    policy_config: dict[str, Any] = Field(default_factory=dict)
    # True when the root Cargo.toml declares [workspace]: members share ./target
    cargo_workspace: bool = False
    # Renovate's config file when the repository uses Renovate for dependency updates; Heurix then
    # leaves out dependabot.yml.
    renovate_config: str | None = None
    existing_node_ci: str | None = None
    # Manifests of ecosystems Heurix doesn't support yet, as "deno.json (Deno)".
    unsupported_markers: list[str] = Field(default_factory=list)
    # Why Kubernetes manifests aren't generated without an explicit [kubernetes] policy: the
    # repository has its own, or several app images that one Deployment can't describe.
    k8s_skip_reason: str | None = None
    # The Prettier config (or package.json) that makes Prettier prefer double quotes in YAML: the
    # files Heurix writes then quote as `"3.12"` instead of `'3.12'`, so `prettier --check` passes.
    yaml_double_quotes: str | None = None

    def sync_required_secrets(self) -> None:
        """Synchronize test_secrets and deployment_secrets into required_secrets without duplicates."""
        for secret in (*self.test_secrets, *self.deployment_secrets):
            if secret not in self.required_secrets:
                self.required_secrets.append(secret)

    @model_validator(mode="after")
    def _sync_required_secrets(self) -> ProjectContext:
        self.sync_required_secrets()
        return self

    def add_explain(self, step: str) -> None:
        self.explain_log.append(step)

    def add_warning(self, message: str) -> None:
        """Record a user-facing warning in both the warnings list and the explain log."""
        self.warnings.append(message)
        self.explain_log.append(f"Warning: {message}")

    def has_language(self, name: str) -> bool:
        return any(lang.language.lower() == name.lower() for lang in self.languages)

    def get_language(self, name: str) -> LanguageContext | None:
        for lang in self.languages:
            if lang.language.lower() == name.lower():
                return lang
        return None

    def get_languages(self, name: str) -> list[LanguageContext]:
        target = name.lower()
        return [lang for lang in self.languages if lang.language.lower() == target]

    def get_primary_language(self) -> LanguageContext | None:
        """
        Determine primary language dynamically using indexed language scores
        (source file volume + root manifest weighting) or recorded language
        metadata, breaking ties deterministically by alphabetized language name.
        """
        if not self.languages:
            return None
        if len(self.languages) == 1:
            return self.languages[0]

        if self.language_scores:
            return min(
                self.languages,
                key=lambda lang: (
                    -self.language_scores.get(lang.language.lower(), 0),
                    lang.language.lower(),
                ),
            )

        return min(
            self.languages,
            key=lambda lang: (
                -lang.confidence,
                lang.language.lower(),
            ),
        )

    def has_deployment_target(self, platform: str) -> bool:
        return any(t.platform.lower() == platform.lower() for t in self.deployment_targets)

    def get_deployment_target(self, platform: str) -> DeploymentTarget | None:
        for t in self.deployment_targets:
            if t.platform.lower() == platform.lower():
                return t
        return None
