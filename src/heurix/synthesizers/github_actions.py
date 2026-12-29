"""
GitHub Actions CI/CD Workflow Synthesizer.
"""

from __future__ import annotations

import copy
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import quote

from heurix.core.context import ProjectContext, ServiceRequirement
from heurix.core.policy import (
    HeurixPolicy,
    StepPolicy,
    is_deployment_secret_key,
    is_sensitive_env_key,
    normalize_service_name,
)
from heurix.synthesizers.base import BaseSynthesizer
from heurix.synthesizers.templating import render_yaml_template

ACTION_VERSIONS: dict[str, str] = {
    "actions/checkout": "v7",
    "astral-sh/setup-uv": "v10.4.0",
    "actions/setup-python": "v7.1.0",
    "snok/install-poetry": "v1",
    "pnpm/action-setup": "v6",
    "actions/setup-node": "v7",
    "oven-sh/setup-bun": "v2",
    "denoland/setup-deno": "v2",
    "dtolnay/rust-toolchain": "stable",
    "Swatinem/rust-cache": "v2",
    "actions/setup-go": "v7",
    "golangci/golangci-lint-action": "v9",
    "amondnet/vercel-action": "v25",
    "FirebaseExtended/action-hosting-deploy": "v0",
}

# netlify-cli major version used by the Netlify deploy job (`npx netlify-cli@<major>`).
NETLIFY_CLI_VERSION = "27"

# One run per branch or PR. A new push cancels a superseded pull-request run, but never a run
# on a pushed branch, so a deploy job on the default branch is never cut off midway.
WORKFLOW_CONCURRENCY: dict[str, str] = {
    "group": "${{ github.workflow }}-${{ github.ref }}",
    "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
}

_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_INVALID_JOB_ID_CHARS_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_MULTI_HYPHEN_RE = re.compile(r"-{2,}")

_ECOSYSTEM_SOURCE_TOKENS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "python",
        ("python", "pyproject.toml", "requirements", "uv.lock", "poetry.lock", "pipfile", "setup.py", "setup.cfg"),
    ),
    ("node", ("node", "package.json", "pnpm", "yarn", "bun")),
    ("rust", ("rust", "cargo.toml", "cargo.lock")),
    ("go", ("go.mod", "go.sum")),
    ("cpp", ("cmakelists", "conan", "vcpkg")),
)

MATRIX_VERSION_KEYS: dict[str, str] = {
    "python": "python-version",
    "node": "node-version",
    "go": "go-version",
    "rust": "toolchain",
}


@dataclass(frozen=True)
class _BuildUnit:
    name: str
    language: str
    working_dir: str
    package_manager: str
    runtime_version: str
    version_source: str
    install_cmd: str | None
    build_cmd: str | None
    test_cmd: str | None
    lint_cmd: str | None
    framework: str | None
    cache_dependency_path: str | None
    matrix_versions: tuple[str, ...]
    unit_test_runner: str | None = None
    e2e_test_runner: str | None = None
    e2e_cmd: str | None = None
    package_manager_spec_file: str | None = None
    needs_corepack: bool = False
    playwright_browsers: tuple[str, ...] = ()
    unit_test_browsers: tuple[str, ...] | None = None  # see LanguageContext
    # Directory holding this crate's target/ (repo root for Cargo workspace members)
    cargo_target_root: str | None = None
    # See MonorepoPackage.deps_build_cmd; runs from the repository root.
    deps_build_cmd: str | None = None
    # See LanguageContext.extra_runtimes: (runtime, version file or "").
    extra_runtimes: tuple[tuple[str, str], ...] = ()


def _normalize_working_dir(raw_path: str | None) -> str:
    """Normalize a relative package or working directory to '.' or POSIX subpath."""
    cleaned = (raw_path or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    return cleaned if cleaned and cleaned != "." else "."


def sanitize_job_id(raw_slug: str, used_ids: set[str]) -> str:
    """
    Sanitize a raw package path or language slug into a unique GitHub Actions job ID
    matching ^[a-zA-Z_][a-zA-Z0-9_-]*$ with length <= 100 chars.
    """
    cleaned = _INVALID_JOB_ID_CHARS_RE.sub("-", str(raw_slug or ""))
    cleaned = _MULTI_HYPHEN_RE.sub("-", cleaned).strip("-")
    if not cleaned:
        cleaned = "pkg"

    base = cleaned if cleaned.startswith("test-") else f"test-{cleaned}"
    base = base[:100].rstrip("-") or "test-pkg"
    if not re.match(r"^[a-zA-Z_]", base):
        base = f"test-{base}"[:100].rstrip("-")

    if base not in used_ids:
        used_ids.add(base)
        return base

    counter = 2
    while True:
        suffix = f"-{counter}"
        prefix = base[: 100 - len(suffix)].rstrip("-") or "test"
        candidate = f"{prefix}{suffix}"
        if candidate not in used_ids:
            used_ids.add(candidate)
            return candidate
        counter += 1


def _collect_build_units(context: ProjectContext) -> list[_BuildUnit]:
    """
    Build normalized, deduplicated execution units from MonorepoPackage and LanguageContext.
    Prefers MonorepoPackage on (working_dir, language) collisions and skips workspace coordinators.
    """
    fallback_versions: dict[str, str] = {}
    for lang in context.languages:
        lang_key = lang.language.lower()
        if lang_key not in fallback_versions and lang.runtime_version:
            fallback_versions[lang_key] = lang.runtime_version

    units: list[_BuildUnit] = []
    seen_keys: set[tuple[str, str]] = set()

    sorted_pkgs = sorted(
        context.monorepo_packages,
        key=lambda p: (_normalize_working_dir(p.path), p.language.lower()),
    )
    for pkg in sorted_pkgs:
        if pkg.in_root_job:
            continue
        wd = _normalize_working_dir(pkg.path)
        lang_key = pkg.language.lower()
        key = (wd, lang_key)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        runtime_ver = pkg.runtime_version or fallback_versions.get(lang_key, "")
        units.append(
            _BuildUnit(
                name=pkg.name,
                language=lang_key,
                working_dir=wd,
                package_manager=pkg.package_manager.lower(),
                runtime_version=runtime_ver,
                version_source=pkg.version_source,
                install_cmd=pkg.install_cmd,
                build_cmd=pkg.build_cmd,
                test_cmd=pkg.test_cmd,
                lint_cmd=pkg.lint_cmd,
                framework=pkg.framework,
                cache_dependency_path=pkg.cache_dependency_path,
                matrix_versions=tuple(str(v).strip() for v in pkg.matrix_versions if str(v).strip()),
                unit_test_runner=pkg.unit_test_runner,
                e2e_test_runner=pkg.e2e_test_runner,
                e2e_cmd=pkg.e2e_cmd,
                playwright_browsers=tuple(pkg.playwright_browsers),
                unit_test_browsers=None if pkg.unit_test_browsers is None else tuple(pkg.unit_test_browsers),
                package_manager_spec_file=pkg.package_manager_spec_file,
                needs_corepack=pkg.needs_corepack,
                deps_build_cmd=pkg.deps_build_cmd,
                extra_runtimes=tuple(pkg.extra_runtimes.items()),
            )
        )

    subpkg_langs: set[str] = {u.language for u in units if u.working_dir != "."}

    for lang in context.languages:
        lang_key = lang.language.lower()
        wd = _normalize_working_dir(lang.working_dir)

        if not lang.runs_workspace:
            if lang.is_workspace_root is True and context.monorepo_packages:
                continue
            if lang.is_workspace_root is None and wd == "." and lang_key in subpkg_langs:
                continue

        key = (wd, lang_key)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        units.append(
            _BuildUnit(
                name=lang.language,
                language=lang_key,
                working_dir=wd,
                package_manager=lang.package_manager.lower(),
                runtime_version=lang.runtime_version,
                version_source=lang.version_source,
                install_cmd=lang.install_cmd,
                build_cmd=lang.build_cmd,
                test_cmd=lang.test_cmd,
                lint_cmd=lang.lint_cmd,
                framework=lang.framework,
                cache_dependency_path=lang.cache_dependency_path,
                matrix_versions=tuple(str(v).strip() for v in lang.matrix_versions if str(v).strip()),
                unit_test_runner=lang.unit_test_runner,
                e2e_test_runner=lang.e2e_test_runner,
                e2e_cmd=lang.e2e_cmd,
                playwright_browsers=tuple(lang.playwright_browsers),
                unit_test_browsers=None if lang.unit_test_browsers is None else tuple(lang.unit_test_browsers),
                package_manager_spec_file=lang.package_manager_spec_file,
                needs_corepack=lang.needs_corepack,
                extra_runtimes=tuple(lang.extra_runtimes.items()),
            )
        )

    if context.cargo_workspace:
        units = [
            replace(u, cargo_target_root=".") if u.language == "rust" and u.working_dir != "." else u for u in units
        ]

    units.sort(key=lambda u: (0 if u.working_dir == "." else 1, u.working_dir, u.language))
    return units


def _infer_service_language(source_file: str) -> str | None:
    src_lower = source_file.lower()
    for lang, tokens in _ECOSYSTEM_SOURCE_TOKENS:
        if any(tok in src_lower for tok in tokens):
            return lang
    if src_lower == "go" or src_lower.startswith("go "):
        return "go"
    return None


def _scope_services_for_units(
    services: Sequence[ServiceRequirement],
    units: Sequence[_BuildUnit],
) -> dict[int, list[ServiceRequirement]]:
    """Scope each ServiceRequirement cleanly to matching test job indices."""
    scoped: dict[int, list[ServiceRequirement]] = {i: [] for i in range(len(units))}
    if not services or not units:
        return scoped

    if len(units) == 1:
        scoped[0] = list(services)
        return scoped

    for svc in services:
        matched: list[int] = []
        if svc.package_path is not None:
            norm_pkg = _normalize_working_dir(svc.package_path)
            if norm_pkg != ".":
                matched = [i for i, u in enumerate(units) if u.working_dir == norm_pkg]
            else:
                matched = [i for i, u in enumerate(units) if u.working_dir == "."]

        if not matched and svc.consumer_dirs:
            # A compose service goes to the jobs for the code of the services that depend on
            # it. When none of that code has a job (a worker in an unsupported language), no
            # job needs the service.
            for dirs in svc.consumer_dirs:
                for candidate in dirs:
                    norm = _normalize_working_dir(candidate)
                    hits = [i for i, u in enumerate(units) if u.working_dir == norm]
                    if hits:
                        matched.extend(i for i in hits if i not in matched)
                        break
            for idx in matched:
                scoped[idx].append(svc)
            continue

        if not matched:
            src_norm = (svc.source_file or "").strip().replace("\\", "/")
            while src_norm.startswith("./"):
                src_norm = src_norm[2:]
            if src_norm:
                matched = [
                    i
                    for i, u in enumerate(units)
                    if u.working_dir != "." and (src_norm == u.working_dir or src_norm.startswith(f"{u.working_dir}/"))
                ]

        if not matched and svc.source_file:
            inferred_lang = _infer_service_language(svc.source_file)
            if inferred_lang:
                matched = [i for i, u in enumerate(units) if u.language == inferred_lang]

        if not matched:
            matched = list(range(len(units)))

        for idx in matched:
            scoped[idx].append(svc)

    return scoped


def _build_services_map_vm(scoped_services: Sequence[ServiceRequirement]) -> dict[str, Any]:
    services_dict: dict[str, Any] = {}
    for svc in scoped_services:
        svc_key = svc.name.lower()
        if svc_key in services_dict:
            continue
        svc_entry: dict[str, Any] = {
            "image": svc.image,
            "env": dict(svc.env) if svc.env else None,
            "ports": [f"{p}:{p}" for p in svc.ports] if svc.ports else None,
            "options": None,
        }

        if "postgres" in svc_key or "postgres" in svc.image.lower():
            svc_entry["options"] = (
                "--health-cmd pg_isready --health-interval 10s --health-timeout 5s --health-retries 5"
            )
        elif "redis" in svc_key or "redis" in svc.image.lower():
            svc_entry["options"] = (
                '--health-cmd "redis-cli ping" --health-interval 10s --health-timeout 5s --health-retries 5'
            )
        elif "mongo" in svc_key or "mongo" in svc.image.lower():
            svc_entry["options"] = (
                '--health-cmd "mongosh --eval \'db.adminCommand(\\"ping\\")\'" --health-interval 10s --health-timeout 5s --health-retries 5'
            )

        services_dict[svc_key] = svc_entry
    return services_dict


def _build_action_step_vm(
    name: str,
    action_repo: str,
    action_shas: dict[str, str],
    with_cfg: dict[str, Any] | None = None,
    action_versions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a plain workflow step view-model referencing a pinned tag or 40-char commit SHA."""
    default_ref = (action_versions or {}).get(action_repo) or ACTION_VERSIONS.get(action_repo, "v4")
    if action_repo == "actions/checkout":
        # Don't leave the job token in .git/config for later steps to pick up.
        with_cfg = {"persist-credentials": False, **(with_cfg or {})}
    step: dict[str, Any] = {"name": name}
    pinned_sha = action_shas.get(action_repo, "").strip()
    if pinned_sha and _SHA40_RE.match(pinned_sha):
        step["uses"] = f"{action_repo}@{pinned_sha}"
        step["uses_comment"] = default_ref
    else:
        step["uses"] = f"{action_repo}@{default_ref}"
    if with_cfg:
        step["with"] = dict(with_cfg)
    return step


def _resolve_job_runner_override(policy: HeurixPolicy, job_id: str) -> str | None:
    """Resolve explicit per-job runner override: [jobs.<id>].runner > [ci.runners].<id>."""
    job_policy = policy.jobs.get(job_id)
    if job_policy and job_policy.runner:
        return job_policy.runner
    ci_runner = policy.ci.runners.get(job_id)
    if ci_runner:
        return ci_runner
    return None


def _resolve_fallback_runner(context: ProjectContext, policy: HeurixPolicy) -> str:
    """Resolve fallback runner preserving context.runner / [engine].runner precedence."""
    ctx_runner = (getattr(context, "runner", None) or "").strip()
    if ctx_runner and ctx_runner != "ubuntu-latest":
        return ctx_runner
    if "runner" in policy.engine.model_fields_set and "os" not in policy.matrix and "os" not in policy.overrides:
        return policy.engine.runner
    return ctx_runner or policy.engine.runner or "ubuntu-latest"


def _convert_custom_step_vm(
    step_policy: StepPolicy,
    action_shas: dict[str, str],
    pin_actions: bool,
) -> dict[str, Any]:
    """Convert a StepPolicy into a step view-model with optional 40-char SHA pinning."""
    step = step_policy.to_step_dict()
    raw_uses = step.get("uses")
    if (
        pin_actions
        and isinstance(raw_uses, str)
        and raw_uses
        and not raw_uses.startswith(("./", "docker://"))
        and "@" in raw_uses
    ):
        action_repo, existing_ref = raw_uses.rsplit("@", 1)
        pinned_sha = action_shas.get(action_repo, "").strip()
        if pinned_sha and _SHA40_RE.match(pinned_sha):
            step["uses"] = f"{action_repo}@{pinned_sha}"
            if not _SHA40_RE.match(existing_ref):
                step["uses_comment"] = existing_ref
            elif action_repo in ACTION_VERSIONS:
                step["uses_comment"] = ACTION_VERSIONS[action_repo]
    return step


def _resolve_effective_env_and_secrets(
    context: ProjectContext,
    policy: HeurixPolicy,
) -> tuple[dict[str, str], list[str], set[str]]:
    """Compute idempotent SEC-02/SEC-03 filtered env_vars, test_secrets, and deployment_secrets."""
    deployment_secret_set: set[str] = {str(s).strip() for s in context.deployment_secrets if str(s).strip()}
    for raw_s in policy.secrets.deploy:
        s = str(raw_s).strip()
        if s:
            deployment_secret_set.add(s)

    effective_test_secrets: list[str] = []
    seen_test_secrets: set[str] = set()
    for raw_s in (*context.test_secrets, *policy.secrets.test):
        s = str(raw_s).strip()
        if not s or s in seen_test_secrets:
            continue
        if s in deployment_secret_set or is_deployment_secret_key(s):
            continue
        seen_test_secrets.add(s)
        effective_test_secrets.append(s)

    effective_env_vars: dict[str, str] = {}
    for raw_k, raw_v in context.env_vars.items():
        k = str(raw_k).strip()
        if not k or is_sensitive_env_key(k) or k in deployment_secret_set or k in seen_test_secrets:
            continue
        effective_env_vars[k] = str(raw_v)
    for raw_k, raw_v in policy.env.items():
        k = str(raw_k).strip()
        if not k or is_sensitive_env_key(k) or k in deployment_secret_set or k in seen_test_secrets:
            continue
        effective_env_vars[k] = str(raw_v)

    return effective_env_vars, effective_test_secrets, deployment_secret_set


def _resolve_os_matrix(context: ProjectContext, runner_override: str | None) -> list[str]:
    """Resolve deduplicated OS build matrix when no per-job runner override is active."""
    if runner_override is not None:
        return []
    raw_os = [str(o).strip() for o in getattr(context, "matrix_os", []) if str(o).strip()]
    os_matrix = list(dict.fromkeys(raw_os))
    return os_matrix if len(os_matrix) > 1 else []


def _build_step_env(
    context: ProjectContext,
    effective_env_vars: dict[str, str] | None,
    effective_test_secrets: Sequence[str] | None,
    effective_deployment_secrets: set[str] | None,
    scoped_services: Sequence[ServiceRequirement] | None = None,
    *,
    require_database_url: bool = False,
) -> dict[str, str]:
    """Build SEC-02/SEC-03 filtered environment dictionary for test and E2E steps."""
    env_source = effective_env_vars if effective_env_vars is not None else context.env_vars
    test_sec_source = effective_test_secrets if effective_test_secrets is not None else context.test_secrets
    deployment_secret_set = (
        effective_deployment_secrets if effective_deployment_secrets is not None else set(context.deployment_secrets)
    )

    step_env: dict[str, str] = {}
    for k, v in env_source.items():
        if not is_sensitive_env_key(k) and k not in deployment_secret_set:
            step_env[k] = str(v)
    for s in test_sec_source:
        if s not in deployment_secret_set and not is_deployment_secret_key(s):
            step_env[s] = f"${{{{ secrets.{s} }}}}"

    ci_policy_env: dict[str, str] = HeurixPolicy.from_raw(context.policy_config).ci.env if scoped_services else {}
    for svc in scoped_services or []:
        svc_name = svc.name.lower()
        if "postgres" in svc_name or "postgres" in svc.image.lower():
            pg_user = quote(svc.env.get("POSTGRES_USER", "test_user") if svc.env else "test_user", safe="")
            pg_pass = quote(
                svc.env.get("POSTGRES_PASSWORD", "test_password") if svc.env else "test_password",
                safe="",
            )
            pg_db = quote(svc.env.get("POSTGRES_DB", "test_db") if svc.env else "test_db", safe="")
            if "DATABASE_URL" in ci_policy_env:
                step_env["DATABASE_URL"] = str(ci_policy_env["DATABASE_URL"])
            elif require_database_url or "DATABASE_URL" in step_env:
                step_env["DATABASE_URL"] = f"postgresql://{pg_user}:{pg_pass}@localhost:5432/{pg_db}"
        elif "mongo" in svc_name or "mongo" in svc.image.lower():
            if "MONGO_URL" in ci_policy_env:
                step_env["MONGO_URL"] = str(ci_policy_env["MONGO_URL"])
            elif "MONGO_URL" in step_env:
                step_env["MONGO_URL"] = "mongodb://localhost:27017/test_db"

            if "MONGODB_URI" in ci_policy_env:
                step_env["MONGODB_URI"] = str(ci_policy_env["MONGODB_URI"])
            elif "MONGODB_URI" in step_env:
                step_env["MONGODB_URI"] = "mongodb://localhost:27017/test_db"
        elif "redis" in svc_name or "redis" in svc.image.lower():
            if "REDIS_URL" in ci_policy_env:
                step_env["REDIS_URL"] = str(ci_policy_env["REDIS_URL"])
            elif "REDIS_URL" in step_env:
                step_env["REDIS_URL"] = "redis://localhost:6379"

    return step_env


def _playwright_install_cmd(unit: _BuildUnit, browsers: Sequence[str]) -> str:
    """Ecosystem-appropriate Playwright install command, limited to `browsers` (all defaults when empty)."""
    if unit.language == "python":
        if unit.package_manager == "uv":
            base = "uv run playwright install --with-deps"
        elif unit.package_manager == "poetry":
            base = "poetry run playwright install --with-deps"
        elif unit.package_manager == "pipenv":
            base = "pipenv run playwright install --with-deps"
        else:
            base = "playwright install --with-deps"
    elif unit.package_manager == "pnpm":
        base = "pnpm exec playwright install --with-deps"
    elif unit.package_manager == "yarn":
        base = "yarn playwright install --with-deps"
    elif unit.package_manager == "bun":
        base = "bunx playwright install --with-deps"
    else:
        base = "npx playwright install --with-deps"
    return " ".join((base, *browsers))


def _build_e2e_steps(
    unit: _BuildUnit, step_env: dict[str, str], context: ProjectContext, runner: str
) -> list[dict[str, Any]]:
    """Build browser setup (when Playwright) and E2E execution step with SEC-03 isolated env."""
    if context.compose_playwright and unit.working_dir == "frontend" and runner.startswith("ubuntu-"):
        # Scope the Compose project to this attempt. Do not start the reverse proxy or deploy services.
        compose = "docker compose -p hx-" + "${{ github.run_id }}-${{ github.run_attempt }}"
        return [
            {"name": name, "working-directory": ".", "run": f"{compose} {cmd}", **extra}
            for name, cmd, extra in (
                ("Build browser test services", "build backend playwright", {}),
                ("Initialize browser test database", "run --rm backend bash scripts/prestart.sh", {}),
                ("Start browser test services", "up -d --wait --wait-timeout 180 backend mailpit", {}),
                ("Run E2E tests (playwright)", "run --rm playwright bun run test", {}),
                ("Stop browser test services", "down", {"if": "always()"}),
            )
        ]
    e2e_steps: list[dict[str, Any]] = []
    if unit.e2e_test_runner == "playwright":
        e2e_steps.append(
            {
                "name": "Install Playwright browsers",
                "run": _playwright_install_cmd(unit, unit.playwright_browsers),
            }
        )
    if unit.e2e_cmd and unit.e2e_cmd.strip():
        run_step: dict[str, Any] = {
            "name": f"Run E2E tests ({unit.e2e_test_runner})",
            "run": unit.e2e_cmd.strip(),
        }
        if step_env:
            run_step["env"] = dict(step_env)
        e2e_steps.append(run_step)
    return e2e_steps


def _build_runtime_setup_steps(
    unit: _BuildUnit,
    *,
    action_shas: dict[str, str],
    effective_version: str,
    effective_runs_on: str,
    ver_matrix: Sequence[str],
    job_id: str,
    action_versions: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Build checkout, pinned runtime setup, package manager setup, and install steps."""

    def _action(name: str, repo: str, with_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        return _build_action_step_vm(name, repo, action_shas, with_cfg, action_versions=action_versions)

    steps: list[dict[str, Any]] = [_action("Checkout repository", "actions/checkout")]

    install_cmd = unit.install_cmd.strip() if isinstance(unit.install_cmd, str) and unit.install_cmd.strip() else None
    cache_dep_path = (
        unit.cache_dependency_path.strip()
        if isinstance(unit.cache_dependency_path, str) and unit.cache_dependency_path.strip()
        else None
    )

    if unit.language == "python":
        py_label = f"Set up Python {effective_version}" if effective_version else "Set up Python"
        if unit.package_manager == "uv":
            uv_with: dict[str, Any] = {"enable-cache": True}
            if unit.working_dir != ".":
                uv_with["working-directory"] = unit.working_dir
            # setup-uv's python-version sets UV_PYTHON, and uv installs that Python itself, so a
            # separate actions/setup-python step would only set the same version twice.
            if effective_version:
                uv_with["python-version"] = effective_version
            steps.append(
                _action(
                    "Install uv",
                    "astral-sh/setup-uv",
                    uv_with,
                )
            )
            if install_cmd:
                steps.append(
                    {
                        "name": "Install dependencies",
                        "run": install_cmd,
                    }
                )
        elif unit.package_manager == "poetry":
            py_with = {"cache": "poetry"}
            if effective_version:
                py_with["python-version"] = effective_version
            if cache_dep_path:
                py_with["cache-dependency-path"] = cache_dep_path
            # actions/setup-python `cache: poetry` needs the poetry executable on PATH first.
            steps.append(
                _action(
                    "Install Poetry",
                    "snok/install-poetry",
                    {"virtualenvs-create": True, "virtualenvs-in-project": True},
                )
            )
            steps.append(
                _action(
                    py_label,
                    "actions/setup-python",
                    py_with,
                )
            )
            if install_cmd:
                steps.append(
                    {
                        "name": "Install dependencies",
                        "run": install_cmd,
                    }
                )
        else:
            py_with = {}
            if effective_version:
                py_with["python-version"] = effective_version
            if unit.package_manager == "pipenv":
                # setup-python's pipenv cache is keyed on Pipfile.lock and fails without one.
                if cache_dep_path and cache_dep_path.endswith("Pipfile.lock"):
                    py_with["cache"] = "pipenv"
                    py_with["cache-dependency-path"] = cache_dep_path
            else:
                if install_cmd and ("requirements" in install_cmd or "pip install -e" in install_cmd):
                    py_with["cache"] = "pip"
                if cache_dep_path:
                    py_with.setdefault("cache", "pip")
                    py_with["cache-dependency-path"] = cache_dep_path
            steps.append(
                _action(
                    py_label,
                    "actions/setup-python",
                    py_with or None,
                )
            )
            if install_cmd:
                steps.append(
                    {
                        "name": "Install dependencies",
                        "run": install_cmd,
                    }
                )

    elif unit.language == "node":
        node_label = f"Set up Node.js {effective_version}" if effective_version else "Set up Node.js"
        if unit.package_manager == "pnpm":
            # pnpm/action-setup fails when both `version` and package.json `packageManager`
            # are set, so defer to `packageManager` whenever the project pins it.
            spec_file = unit.package_manager_spec_file
            if spec_file:
                pnpm_with: dict[str, Any] | None = (
                    None if spec_file == "package.json" else {"package_json_file": spec_file}
                )
            else:
                pnpm_with = {"version": "9"}
            steps.append(
                _action(
                    "Install pnpm",
                    "pnpm/action-setup",
                    pnpm_with,
                )
            )
            # setup-node fails the job when caching is on and no lockfile exists.
            node_with: dict[str, Any] = {"cache": "pnpm"} if cache_dep_path else {}
            if effective_version:
                node_with["node-version"] = effective_version
            if cache_dep_path:
                node_with["cache-dependency-path"] = cache_dep_path
            steps.append(
                _action(
                    node_label,
                    "actions/setup-node",
                    node_with,
                )
            )
            if install_cmd:
                steps.append(
                    {
                        "name": "Install dependencies",
                        "run": install_cmd,
                    }
                )
        elif unit.package_manager == "yarn":
            if unit.needs_corepack:
                # Before setup-node, whose Yarn cache lookup already runs the pinned version.
                steps.append({"name": "Enable Corepack", "run": "corepack enable"})
            # setup-node fails the job when caching is on and no lockfile exists.
            node_with = {"cache": "yarn"} if cache_dep_path else {}
            if effective_version:
                node_with["node-version"] = effective_version
            if cache_dep_path:
                node_with["cache-dependency-path"] = cache_dep_path
            steps.append(
                _action(
                    node_label,
                    "actions/setup-node",
                    node_with,
                )
            )
            if install_cmd:
                steps.append(
                    {
                        "name": "Install dependencies",
                        "run": install_cmd,
                    }
                )
        elif unit.package_manager == "bun":
            steps.append(
                _action(
                    "Set up Bun",
                    "oven-sh/setup-bun",
                    {"bun-version-file": unit.package_manager_spec_file}
                    if unit.package_manager_spec_file
                    else {"bun-version": "latest"},
                )
            )
            if install_cmd:
                steps.append(
                    {
                        "name": "Install dependencies",
                        "run": install_cmd,
                    }
                )
        else:
            # setup-node fails the job when caching is on and no lockfile exists.
            node_with = {"cache": "npm"} if cache_dep_path else {}
            if effective_version:
                node_with["node-version"] = effective_version
            if cache_dep_path:
                node_with["cache-dependency-path"] = cache_dep_path
            steps.append(
                _action(
                    node_label,
                    "actions/setup-node",
                    node_with,
                )
            )
            if install_cmd:
                steps.append(
                    {
                        "name": "Install dependencies",
                        "run": install_cmd,
                    }
                )

    elif unit.language == "rust":
        rust_label = f"Set up Rust ({effective_version})" if effective_version else "Set up Rust"
        rust_with: dict[str, Any] | None = {"toolchain": effective_version} if effective_version else None
        steps.append(
            _action(
                rust_label,
                "dtolnay/rust-toolchain",
                rust_with,
            )
        )
        rust_cache_with: dict[str, Any] | None = None
        if unit.working_dir != ".":
            rust_cache_with = {
                "workspaces": f"{unit.cargo_target_root or unit.working_dir} -> target",
                "prefix-key": job_id,
            }
        steps.append(_action("Rust Cache", "Swatinem/rust-cache", rust_cache_with))

    elif unit.language == "go":
        go_label = f"Set up Go {effective_version}" if effective_version else "Set up Go"
        go_with: dict[str, Any] = {"cache": True}
        if effective_version:
            go_with["go-version"] = effective_version
        if cache_dep_path:
            go_with["cache-dependency-path"] = cache_dep_path
        steps.append(
            _action(
                go_label,
                "actions/setup-go",
                go_with,
            )
        )
        if install_cmd:
            steps.append(
                {
                    "name": "Download Go dependencies",
                    "run": install_cmd,
                }
            )

    elif unit.language == "cpp":
        apt_pkgs = "cmake ninja-build build-essential"
        if unit.lint_cmd and "clang-tidy" in unit.lint_cmd:
            apt_pkgs += " clang-tidy"
        cpp_apt_run = f"sudo apt-get update && sudo apt-get install -y {apt_pkgs}"
        ver_suffix = f" ({unit.runtime_version})" if unit.runtime_version else ""

        if effective_runs_on == "${{ matrix.os }}":
            steps.append(
                {
                    "name": f"Install build tools (Linux){ver_suffix}",
                    "if": "runner.os == 'Linux'",
                    "run": cpp_apt_run,
                }
            )
            steps.append(
                {
                    "name": f"Install build tools (macOS){ver_suffix}",
                    "if": "runner.os == 'macOS'",
                    "run": "brew install cmake ninja",
                }
            )
            steps.append(
                {
                    "name": f"Install build tools (Windows){ver_suffix}",
                    "if": "runner.os == 'Windows'",
                    "run": "choco install cmake ninja",
                }
            )
        else:
            runner_lower = effective_runs_on.lower()
            if "macos" in runner_lower:
                cpp_install_run = "brew install cmake ninja"
            elif "windows" in runner_lower:
                cpp_install_run = "choco install cmake ninja"
            else:
                cpp_install_run = cpp_apt_run
            steps.append(
                {
                    "name": f"Install build tools{ver_suffix}",
                    "run": cpp_install_run,
                }
            )

    for runtime, version_file in unit.extra_runtimes:
        if runtime == "bun":
            bun_with = {"bun-version-file": version_file} if version_file else {"bun-version": "latest"}
            steps.append(_action("Set up Bun", "oven-sh/setup-bun", bun_with))
        elif runtime == "deno":
            deno_with = {"deno-version-file": version_file} if version_file else {"deno-version": "v2.x"}
            steps.append(_action("Set up Deno", "denoland/setup-deno", deno_with))

    if unit.deps_build_cmd:
        deps_step: dict[str, Any] = {"name": "Build workspace dependencies", "run": unit.deps_build_cmd}
        if unit.working_dir != ".":
            deps_step["working-directory"] = "."
        steps.append(deps_step)

    return steps


def _build_cmd_step(unit: _BuildUnit, step_env: dict[str, str]) -> dict[str, Any]:
    """
    The build step. A build that renders pages or bakes in config (``next build``, Vite)
    reads the same variables as the tests, so it gets the test step's env too.
    """
    step: dict[str, Any] = {"name": f"Build ({unit.language})", "run": unit.build_cmd}
    if step_env:
        step["env"] = dict(step_env)
    return step


def _build_test_job_vm(
    unit: _BuildUnit,
    context: ProjectContext,
    runner: str,
    action_shas: dict[str, str],
    job_id: str,
    scoped_services: Sequence[ServiceRequirement],
    *,
    runner_override: str | None = None,
    pre_steps: Sequence[dict[str, Any]] = (),
    post_steps: Sequence[dict[str, Any]] = (),
    effective_env_vars: dict[str, str] | None = None,
    effective_test_secrets: Sequence[str] | None = None,
    effective_deployment_secrets: set[str] | None = None,
    include_combined_e2e: bool = False,
    action_versions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a single CI test job view-model for a normalized _BuildUnit."""
    os_matrix = _resolve_os_matrix(context, runner_override)

    matrix_key = MATRIX_VERSION_KEYS.get(unit.language)
    raw_vers = [str(v).strip() for v in unit.matrix_versions if str(v).strip()]
    ver_matrix = list(dict.fromkeys(raw_vers))
    if unit.language == "node" and unit.package_manager == "bun":
        ver_matrix = []
    ver_matrix = ver_matrix if (matrix_key and len(ver_matrix) > 1) else []

    matrix_dict: dict[str, list[str]] = {}
    if os_matrix:
        matrix_dict["os"] = os_matrix
    if ver_matrix and matrix_key:
        matrix_dict[matrix_key] = ver_matrix

    effective_runs_on = (
        runner_override if runner_override is not None else ("${{ matrix.os }}" if os_matrix else runner)
    )
    effective_version = f"${{{{ matrix.{matrix_key} }}}}" if (ver_matrix and matrix_key) else unit.runtime_version

    job: dict[str, Any] = {
        "name": None,
        "needs": None,
        "if": None,
        "runs-on": effective_runs_on,
        "defaults": {"run": {"working-directory": unit.working_dir}} if unit.working_dir != "." else None,
        "strategy": {"fail-fast": False, "matrix": matrix_dict} if matrix_dict else None,
        "services": _build_services_map_vm(scoped_services) if scoped_services else None,
        "steps": [],
    }

    steps = _build_runtime_setup_steps(
        unit,
        action_shas=action_shas,
        effective_version=effective_version,
        effective_runs_on=effective_runs_on,
        ver_matrix=ver_matrix,
        job_id=job_id,
        action_versions=action_versions,
    )

    if pre_steps:
        steps.extend(copy.deepcopy(step) for step in pre_steps)

    step_env = _build_step_env(
        context,
        effective_env_vars,
        effective_test_secrets,
        effective_deployment_secrets,
        scoped_services=scoped_services,
        require_database_url=context.backend_prestart and unit.working_dir == "backend",
    )

    # Build and Lint steps (run build before lint for cpp to generate compile_commands.json)
    if unit.language == "cpp":
        if unit.build_cmd:
            steps.append(_build_cmd_step(unit, step_env))
        if unit.lint_cmd:
            steps.append(
                {
                    "name": f"Lint code ({unit.language})",
                    "run": unit.lint_cmd,
                }
            )
    elif unit.language == "go":
        if unit.lint_cmd:
            # The detector only sets lint_cmd for a golangci-lint v2 config. `latest` keeps the
            # linter built with a Go release at least as new as the module's `go` directive;
            # a fixed version stops working once the module moves to a newer Go.
            lint_with: dict[str, Any] = {"version": "latest"}
            if unit.working_dir != ".":
                lint_with["working-directory"] = unit.working_dir
            steps.append(
                _build_action_step_vm(
                    "Run golangci-lint",
                    "golangci/golangci-lint-action",
                    action_shas,
                    lint_with,
                    action_versions=action_versions,
                )
            )
        if unit.build_cmd:
            steps.append(_build_cmd_step(unit, step_env))
    else:
        if unit.lint_cmd:
            steps.append(
                {
                    "name": f"Lint code ({unit.language})",
                    "run": unit.lint_cmd,
                }
            )
        if unit.build_cmd:
            steps.append(_build_cmd_step(unit, step_env))

    if context.build_frontend_for_backend and unit.working_dir == "backend" and unit.language == "python":
        frontend = next(p for p in context.monorepo_packages if p.path == "frontend")
        spec = frontend.package_manager_spec_file
        steps.append(
            _build_action_step_vm(
                "Set up Bun",
                "oven-sh/setup-bun",
                action_shas,
                {"bun-version-file": spec} if spec else {"bun-version": "latest"},
                action_versions=action_versions,
            )
        )
        steps.extend(
            [
                {
                    "name": "Install frontend dependencies",
                    "working-directory": "frontend",
                    "run": frontend.install_cmd or "bun install",
                },
                {"name": "Build frontend for backend", "working-directory": "frontend", "run": "bun run build"},
            ]
        )
        if context.backend_prestart:
            steps.append(
                {"name": "Initialize backend database", "run": "uv run bash scripts/prestart.sh", "env": step_env}
            )

    combined_e2e_steps: list[dict[str, Any]] = []
    if (
        include_combined_e2e
        and unit.e2e_test_runner
        and unit.e2e_cmd
        and unit.e2e_cmd.strip() != (unit.test_cmd or "").strip()
    ):
        combined_e2e_steps = _build_e2e_steps(unit, step_env, context, effective_runs_on)

    if unit.test_cmd and unit.unit_test_browsers is not None:
        browsers = unit.unit_test_browsers
        install_name = "Install Playwright browsers"
        if any(step["name"] == install_name for step in combined_e2e_steps):
            # One install covers both suites; an empty list means every default browser.
            both = browsers and unit.playwright_browsers
            browsers = tuple(dict.fromkeys((*browsers, *unit.playwright_browsers))) if both else ()
            combined_e2e_steps = [step for step in combined_e2e_steps if step["name"] != install_name]
        steps.append({"name": install_name, "run": _playwright_install_cmd(unit, browsers)})

    # Test step (SEC-02 env redaction + SEC-03 secret isolation)
    if unit.test_cmd:
        step_obj: dict[str, Any] = {
            "name": f"Run tests ({unit.language})",
            "run": unit.test_cmd,
        }
        if step_env:
            step_obj["env"] = dict(step_env)

        steps.append(step_obj)

    steps.extend(combined_e2e_steps)

    if post_steps:
        steps.extend(copy.deepcopy(step) for step in post_steps)

    job["steps"] = steps
    return job


def _build_e2e_job_vm(
    unit: _BuildUnit,
    context: ProjectContext,
    runner: str,
    action_shas: dict[str, str],
    job_id: str,
    *,
    runner_override: str | None = None,
    pre_steps: Sequence[dict[str, Any]] = (),
    post_steps: Sequence[dict[str, Any]] = (),
    effective_env_vars: dict[str, str] | None = None,
    effective_test_secrets: Sequence[str] | None = None,
    effective_deployment_secrets: set[str] | None = None,
) -> dict[str, Any]:
    """Build a parallel CI E2E job view-model with pinned runtime, browser setup, and SEC-03 isolation."""
    os_matrix = _resolve_os_matrix(context, runner_override)
    matrix_dict: dict[str, list[str]] = {"os": os_matrix} if os_matrix else {}
    effective_runs_on = (
        runner_override if runner_override is not None else ("${{ matrix.os }}" if os_matrix else runner)
    )

    steps = _build_runtime_setup_steps(
        unit,
        action_shas=action_shas,
        effective_version=unit.runtime_version,
        effective_runs_on=effective_runs_on,
        ver_matrix=[],
        job_id=job_id,
    )

    if pre_steps:
        steps.extend(copy.deepcopy(step) for step in pre_steps)

    step_env = _build_step_env(
        context,
        effective_env_vars,
        effective_test_secrets,
        effective_deployment_secrets,
        scoped_services=None,
    )
    steps.extend(_build_e2e_steps(unit, step_env, context, effective_runs_on))

    if post_steps:
        steps.extend(copy.deepcopy(step) for step in post_steps)

    return {
        "name": None,
        "needs": None,
        "if": None,
        "runs-on": effective_runs_on,
        "defaults": {"run": {"working-directory": unit.working_dir}} if unit.working_dir != "." else None,
        "strategy": {"fail-fast": False, "matrix": matrix_dict} if matrix_dict else None,
        "services": None,
        "steps": steps,
    }


def _build_deploy_jobs_vm(
    context: ProjectContext,
    deploy_needs: Any,
    deploy_if: str,
    action_shas: dict[str, str],
    policy: HeurixPolicy,
    units: Sequence[_BuildUnit] = (),
) -> dict[str, dict[str, Any]]:
    """Build deployment job view-models for detected cloud deployment targets."""
    deploy_jobs: dict[str, dict[str, Any]] = {}
    for target in getattr(context, "deployment_targets", []):
        if target.platform == "netlify":
            job_policy = policy.jobs.get("deploy_netlify")
            pre_steps = [
                _convert_custom_step_vm(s, action_shas, policy.ci.pin_actions)
                for s in (job_policy.pre_steps if job_policy else ())
            ]
            post_steps = [
                _convert_custom_step_vm(s, action_shas, policy.ci.pin_actions)
                for s in (job_policy.post_steps if job_policy else ())
            ]
            runs_on = _resolve_job_runner_override(policy, "deploy_netlify") or "ubuntu-latest"
            # Netlify's build needs the project's dependencies, so set up the root Node project
            # first. A plain static site (no package.json) only needs the checkout: the runner's
            # preinstalled Node runs netlify-cli.
            node_unit = next((u for u in units if u.language == "node" and u.working_dir == "."), None)
            if node_unit is not None:
                setup_steps = _build_runtime_setup_steps(
                    node_unit,
                    action_shas=action_shas,
                    effective_version=node_unit.runtime_version,
                    effective_runs_on=runs_on,
                    ver_matrix=(),
                    job_id="deploy_netlify",
                    action_versions=policy.ci.action_versions,
                )
            else:
                setup_steps = [
                    _build_action_step_vm(
                        "Checkout repository",
                        "actions/checkout",
                        action_shas,
                        action_versions=policy.ci.action_versions,
                    )
                ]
            deploy_jobs["deploy_netlify"] = {
                "name": "Deploy to Netlify",
                "needs": deploy_needs,
                "if": deploy_if,
                "runs-on": runs_on,
                "defaults": None,
                "strategy": None,
                "services": None,
                "steps": [
                    *setup_steps,
                    *pre_steps,
                    {
                        "name": "Deploy to Netlify (Production)",
                        "run": f"npx --yes netlify-cli@{NETLIFY_CLI_VERSION} deploy --build --prod",
                        "env": {
                            "NETLIFY_AUTH_TOKEN": "${{ secrets.NETLIFY_AUTH_TOKEN }}",
                            "NETLIFY_SITE_ID": "${{ secrets.NETLIFY_SITE_ID }}",
                        },
                    },
                    *post_steps,
                ],
            }
        elif target.platform == "vercel":
            job_policy = policy.jobs.get("deploy_vercel")
            pre_steps = [
                _convert_custom_step_vm(s, action_shas, policy.ci.pin_actions)
                for s in (job_policy.pre_steps if job_policy else ())
            ]
            post_steps = [
                _convert_custom_step_vm(s, action_shas, policy.ci.pin_actions)
                for s in (job_policy.post_steps if job_policy else ())
            ]
            deploy_jobs["deploy_vercel"] = {
                "name": "Deploy to Vercel",
                "needs": deploy_needs,
                "if": deploy_if,
                "runs-on": _resolve_job_runner_override(policy, "deploy_vercel") or "ubuntu-latest",
                "defaults": None,
                "strategy": None,
                "services": None,
                "steps": [
                    _build_action_step_vm("Checkout repository", "actions/checkout", action_shas),
                    *pre_steps,
                    _build_action_step_vm(
                        "Deploy to Vercel (Production)",
                        "amondnet/vercel-action",
                        action_shas,
                        {
                            "vercel-token": "${{ secrets.VERCEL_TOKEN }}",
                            "vercel-org-id": "${{ secrets.VERCEL_ORG_ID }}",
                            "vercel-project-id": "${{ secrets.VERCEL_PROJECT_ID }}",
                            "vercel-args": "--prod",
                        },
                    ),
                    *post_steps,
                ],
            }
        elif target.platform == "firebase":
            job_policy = policy.jobs.get("deploy_firebase")
            pre_steps = [
                _convert_custom_step_vm(s, action_shas, policy.ci.pin_actions)
                for s in (job_policy.pre_steps if job_policy else ())
            ]
            post_steps = [
                _convert_custom_step_vm(s, action_shas, policy.ci.pin_actions)
                for s in (job_policy.post_steps if job_policy else ())
            ]
            deploy_jobs["deploy_firebase"] = {
                "name": "Deploy to Firebase",
                "needs": deploy_needs,
                "if": deploy_if,
                "runs-on": _resolve_job_runner_override(policy, "deploy_firebase") or "ubuntu-latest",
                "defaults": None,
                "strategy": None,
                "services": None,
                "steps": [
                    _build_action_step_vm("Checkout repository", "actions/checkout", action_shas),
                    *pre_steps,
                    _build_action_step_vm(
                        "Deploy to Firebase Hosting",
                        "FirebaseExtended/action-hosting-deploy",
                        action_shas,
                        {
                            "repoToken": "${{ secrets.GITHUB_TOKEN }}",
                            "firebaseServiceAccount": "${{ secrets.FIREBASE_SERVICE_ACCOUNT }}",
                            "projectId": target.project_id or context.repo_name,
                            "channelId": "live",
                        },
                    ),
                    *post_steps,
                ],
            }
    return deploy_jobs


class GitHubActionsSynthesizer(BaseSynthesizer):
    @property
    def name(self) -> str:
        return "GitHub Actions CI"

    def synthesize(self, context: ProjectContext) -> dict[str, str]:
        policy = HeurixPolicy.from_raw(context.policy_config)

        if context.existing_node_ci:
            return {}

        default_branch = policy.ci.default_branch
        trigger_branches: list[str] = []
        # An explicit default_branch is the only branch; without one, cover both common names.
        candidates = (
            (default_branch,) if "default_branch" in policy.ci.model_fields_set else (default_branch, "main", "master")
        )
        for branch in candidates:
            if branch not in trigger_branches:
                trigger_branches.append(branch)

        action_shas: dict[str, str] = (
            {str(k): str(v) for k, v in policy.ci.action_shas.items()} if policy.ci.pin_actions else {}
        )

        fallback_runner = _resolve_fallback_runner(context, policy)

        excluded_services = {
            normalize_service_name(item) for item in policy.services.exclude if isinstance(item, str) and item.strip()
        }
        effective_services = [
            svc for svc in context.services if normalize_service_name(svc.name) not in excluded_services
        ]

        raw_units = _collect_build_units(context)
        units = [
            replace(u, lint_cmd=None) if (u.lint_cmd and not policy.linters.is_enabled_for(u.language)) else u
            for u in raw_units
        ]

        effective_env_vars, effective_test_secrets, effective_deployment_secrets = _resolve_effective_env_and_secrets(
            context, policy
        )

        global_pre_steps = [
            _convert_custom_step_vm(s, action_shas, policy.ci.pin_actions) for s in policy.ci.steps.pre_test
        ]
        global_post_steps = [
            _convert_custom_step_vm(s, action_shas, policy.ci.pin_actions) for s in policy.ci.steps.post_test
        ]

        def _explicit_job_steps(job_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            job_policy = policy.jobs.get(job_id)
            job_pre = [
                _convert_custom_step_vm(s, action_shas, policy.ci.pin_actions)
                for s in (job_policy.pre_steps if job_policy else ())
            ]
            job_post = [
                _convert_custom_step_vm(s, action_shas, policy.ci.pin_actions)
                for s in (job_policy.post_steps if job_policy else ())
            ]
            return job_pre, job_post

        def _job_steps_for(job_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            job_pre, job_post = _explicit_job_steps(job_id)
            return ([*global_pre_steps, *job_pre], [*job_post, *global_post_steps])

        path_filters: list[str] | None = None
        if context.is_monorepo:
            has_root_unit = any(u.working_dir == "." for u in units)
            sub_paths = sorted(
                {
                    f"{wd}/**"
                    for wd in (
                        [_normalize_working_dir(pkg.path) for pkg in context.monorepo_packages]
                        + [u.working_dir for u in units]
                    )
                    if wd != "."
                }
            )
            # Root files (lockfiles, workspace manifests, turbo.json) and the workflow
            # itself affect every package, so changes to them must still trigger CI.
            # A job for the root package tests the whole tree, so there is nothing to filter.
            if sub_paths and not has_root_unit:
                path_filters = ["*", ".github/workflows/**", *sub_paths]

        # Explicit [ci].paths / [ci].paths_ignore policy wins over the inferred filter.
        path_ignore_filters: list[str] | None = None
        if policy.ci.paths is not None:
            path_filters = list(policy.ci.paths) or None
        if policy.ci.paths_ignore:
            if path_filters:
                # GitHub rejects `paths` and `paths-ignore` on the same event, so
                # fold the ignores into `paths` as trailing negation patterns.
                path_filters = [*path_filters, *(f"!{p}" for p in policy.ci.paths_ignore)]
            else:
                path_ignore_filters = list(policy.ci.paths_ignore)

        has_unit_runner = any(bool(u.unit_test_runner) for u in units)
        e2e_units = [u for u in units if u.e2e_test_runner and u.e2e_cmd]
        has_unit_and_e2e = has_unit_runner and bool(e2e_units)
        split_e2e = getattr(context, "split_e2e_jobs", None)
        separate_e2e = has_unit_and_e2e and split_e2e is not False

        def _combine_e2e(unit: _BuildUnit) -> bool:
            # With no separate E2E job, a package whose only tests are its E2E suite (its `test`
            # script runs Playwright) runs them in its own job, which then installs the browsers.
            return split_e2e is False or (unit.language == "node" and not separate_e2e and not unit.test_cmd)

        jobs_vm: dict[str, dict[str, Any]] = {}
        test_job_ids: list[str] = []
        if not units and not context.containers:
            # `hx generate --allow-empty` on a repository with nothing detected: a scaffold to fill in.
            pre_steps, post_steps = _job_steps_for("test")
            jobs_vm["test"] = {
                "name": None,
                "needs": None,
                "if": None,
                "runs-on": _resolve_job_runner_override(policy, "test") or fallback_runner,
                "defaults": None,
                "strategy": None,
                "services": None,
                "steps": [
                    _build_action_step_vm("Checkout repository", "actions/checkout", action_shas),
                    *copy.deepcopy(pre_steps),
                    *copy.deepcopy(post_steps),
                ],
            }
            test_job_ids.append("test")
        elif units:
            single_root_compat = (
                len(units) == 1
                and units[0].working_dir == "."
                and not (context.is_monorepo and context.monorepo_packages)
            )
            scoped_by_idx = _scope_services_for_units(effective_services, units)
            if single_root_compat:
                pre_steps, post_steps = _job_steps_for("test")
                jobs_vm["test"] = _build_test_job_vm(
                    units[0],
                    context,
                    fallback_runner,
                    action_shas,
                    "test",
                    scoped_by_idx.get(0, ()),
                    runner_override=_resolve_job_runner_override(policy, "test"),
                    pre_steps=pre_steps,
                    post_steps=post_steps,
                    effective_env_vars=effective_env_vars,
                    effective_test_secrets=effective_test_secrets,
                    effective_deployment_secrets=effective_deployment_secrets,
                    include_combined_e2e=_combine_e2e(units[0]),
                    action_versions=policy.ci.action_versions,
                )
                test_job_ids.append("test")
            else:
                wd_counts = Counter(u.working_dir for u in units)
                used_ids: set[str] = set()
                for idx, unit in enumerate(units):
                    if unit.working_dir == ".":
                        raw_slug = unit.language
                    elif wd_counts[unit.working_dir] > 1:
                        raw_slug = f"{unit.working_dir}-{unit.language}"
                    else:
                        raw_slug = unit.working_dir
                    job_id = sanitize_job_id(raw_slug, used_ids)
                    pre_steps, post_steps = _job_steps_for(job_id)
                    jobs_vm[job_id] = _build_test_job_vm(
                        unit,
                        context,
                        fallback_runner,
                        action_shas,
                        job_id,
                        scoped_by_idx.get(idx, ()),
                        runner_override=_resolve_job_runner_override(policy, job_id),
                        pre_steps=pre_steps,
                        post_steps=post_steps,
                        effective_env_vars=effective_env_vars,
                        effective_test_secrets=effective_test_secrets,
                        effective_deployment_secrets=effective_deployment_secrets,
                        include_combined_e2e=_combine_e2e(unit),
                        action_versions=policy.ci.action_versions,
                    )
                    test_job_ids.append(job_id)

            if separate_e2e:
                e2e_used_ids: set[str] = set(jobs_vm.keys())
                for e2e_unit in e2e_units:
                    if len(e2e_units) == 1 and "test-e2e" not in e2e_used_ids:
                        e2e_job_id = "test-e2e"
                        e2e_used_ids.add(e2e_job_id)
                    else:
                        e2e_job_id = sanitize_job_id("e2e", e2e_used_ids)
                    e2e_pre_steps, e2e_post_steps = _explicit_job_steps(e2e_job_id)
                    jobs_vm[e2e_job_id] = _build_e2e_job_vm(
                        e2e_unit,
                        context,
                        fallback_runner,
                        action_shas,
                        e2e_job_id,
                        runner_override=_resolve_job_runner_override(policy, e2e_job_id),
                        pre_steps=e2e_pre_steps,
                        post_steps=e2e_post_steps,
                        effective_env_vars=effective_env_vars,
                        effective_test_secrets=effective_test_secrets,
                        effective_deployment_secrets=effective_deployment_secrets,
                    )
                    test_job_ids.append(e2e_job_id)

        deploy_needs: Any = (test_job_ids[0] if test_job_ids == ["test"] else list(test_job_ids)) or None
        deploy_if = f"github.ref == 'refs/heads/{default_branch}' && github.event_name == 'push'"
        if policy.ci.include_deploy:
            jobs_vm.update(_build_deploy_jobs_vm(context, deploy_needs, deploy_if, action_shas, policy, units))

        if not jobs_vm:
            # Nothing to build or test (a Dockerfile-only repository, or one whose code is in a
            # language Heurix doesn't support): a job that only checks out the code would always pass.
            return {}

        for job_vm in jobs_vm.values():
            job_vm.setdefault("timeout-minutes", policy.ci.timeout_minutes)

        permissions_vm = dict(policy.ci.permissions) if policy.ci.permissions else {"contents": "read"}
        workflow_vm: dict[str, Any] = {
            "name": "CI",
            "permissions": permissions_vm,
            "concurrency": WORKFLOW_CONCURRENCY,
            "on": {
                "push": {
                    "branches": list(trigger_branches),
                    "paths": list(path_filters) if path_filters else None,
                    "paths-ignore": list(path_ignore_filters) if path_ignore_filters else None,
                },
                "pull_request": {
                    "branches": list(trigger_branches),
                    "paths": list(path_filters) if path_filters else None,
                    "paths-ignore": list(path_ignore_filters) if path_ignore_filters else None,
                },
            },
            "jobs": jobs_vm,
        }

        rendered = render_yaml_template(
            "workflows/ci.yml.j2",
            workflow_vm,
            repo_root=context.repo_root or None,
            templates_dir=policy.engine.templates_dir,
        )
        return {".github/workflows/ci.yml": rendered}
