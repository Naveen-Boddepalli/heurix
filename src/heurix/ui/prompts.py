"""
Interactive Ambiguity Resolution and Hook Prompts with Non-TTY / EOFError Safety.

Uses questionary when the optional ``interactive`` extra is installed, rich prompts otherwise.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.prompt import Confirm

from heurix.core.context import (
    DeploymentTarget,
    LanguageContext,
    MonorepoPackage,
    ProjectContext,
    ServiceRequirement,
)

console = Console()


# ---------------------------------------------------------------------------
# Prompt backends
# ---------------------------------------------------------------------------
# questionary (arrow-key menus) is optional: `pip install "heurix[interactive]"`.
# Without it, prompts fall back to rich's line-based input, so the default install
# avoids questionary, prompt_toolkit and wcwidth (~10 MB). Both backends return
# None when the user cancels (Ctrl-C), and callers treat None as "keep the default".

_questionary: Any = None
_questionary_checked = False


def _get_questionary() -> Any:
    """Return the questionary module if the optional extra is installed, else None (loaded lazily)."""
    global _questionary, _questionary_checked
    if not _questionary_checked:
        _questionary_checked = True
        try:
            import questionary

            _questionary = questionary
        except ImportError:
            _questionary = None
    return _questionary


def __getattr__(name: str):
    """Module-level attribute fallback for external consumers/mocking."""
    if name == "questionary":
        return _get_questionary()
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")


def _cancelled() -> None:
    console.print("\nCancelled by user")


def _ask_confirm(message: str, *, default: bool) -> bool | None:
    q = _get_questionary()
    if q is not None:
        return q.confirm(message, default=default).ask()
    try:
        return Confirm.ask(escape(message), default=default, console=console)
    except KeyboardInterrupt:
        _cancelled()
        return None


def _ask_select(message: str, options: Sequence[tuple[str, str, str]]) -> str | None:
    """Pick one option. ``options`` are (shortcut key, label, value); the first is the default."""
    q = _get_questionary()
    if q is not None:
        choices = [q.Choice(title=f"[{key.upper()}] {label}", value=value) for key, label, value in options]
        return q.select(message, choices=choices).ask()

    keys = [key.lower() for key, _, _ in options]
    console.print(escape(message))
    for key, label, _ in options:
        console.print(f"  [bold]{escape(key.lower())}[/bold]  {escape(label)}")
    prompt = escape(f"Choose [{'/'.join(keys)}] ({keys[0]}): ")
    try:
        while True:
            answer = console.input(prompt).strip().lower() or keys[0]
            if answer in keys:
                return options[keys.index(answer)][2]
            console.print(f"[red]Please enter one of: {escape(', '.join(keys))}[/red]")
    except KeyboardInterrupt:
        _cancelled()
        return None


def _parse_selection(answer: str, count: int) -> list[int] | None:
    """Parse '1,3', '1 3', 'all' or 'none' into sorted 0-based indexes; None when invalid."""
    answer = answer.strip().lower()
    if answer in ("", "all", "a"):
        return list(range(count))
    if answer in ("none", "n", "-"):
        return []
    picked: set[int] = set()
    for token in answer.replace(",", " ").split():
        if not token.isdigit() or not 1 <= int(token) <= count:
            return None
        picked.add(int(token) - 1)
    return sorted(picked)


def _ask_checkbox(message: str, options: Sequence[tuple[str, str]]) -> list[str] | None:
    """Pick any number of options, all selected by default. ``options`` are (label, value)."""
    q = _get_questionary()
    if q is not None:
        choices = [q.Choice(title=label, value=value, checked=True) for label, value in options]
        return q.checkbox(message, choices=choices).ask()

    console.print(escape(message))
    for index, (label, _) in enumerate(options, start=1):
        console.print(f"  [bold]{index}[/bold]  {escape(label)}")
    prompt = escape("Include which? Numbers like 1,3, 'all' or 'none' (all): ")
    try:
        while True:
            indexes = _parse_selection(console.input(prompt), len(options))
            if indexes is not None:
                return [options[i][1] for i in indexes]
            console.print(f"[red]Enter numbers from 1 to {len(options)}, 'all' or 'none'.[/red]")
    except KeyboardInterrupt:
        _cancelled()
        return None


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


def is_interactive_tty() -> bool:
    """Return True only when stdin is attached to an interactive terminal."""
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except Exception:
        return False


def prompt_conflict_resolution(file_path: str, non_interactive: bool = False) -> str:
    """
    Prompt user when an existing file would be modified.
    Returns: 'apply', 'diff', 'skip', or 'backup'
    """
    if non_interactive or not is_interactive_tty():
        return "apply"

    try:
        choice = _ask_select(
            f"File '{file_path}' already exists. What would you like to do?",
            [
                ("a", "Apply changes (non-destructive smart merge)", "apply"),
                ("d", "View diff preview", "diff"),
                ("b", "Backup & overwrite", "backup"),
                ("s", "Skip file", "skip"),
            ],
        )
        return choice or "apply"
    except EOFError:
        return "apply"


def prompt_e2e_split(
    unit_runners: Sequence[str],
    e2e_runners: Sequence[str],
    *,
    non_interactive: bool = False,
) -> bool:
    """
    Prompt whether to isolate detected E2E tests into a parallel 'test-e2e' job.
    Defaults to True in headless/non-TTY modes.
    """
    if non_interactive or not is_interactive_tty():
        return True

    try:
        answer = _ask_confirm(
            f"Detected both unit ({', '.join(unit_runners)}) and E2E ({', '.join(e2e_runners)}) "
            "test runners. Isolate E2E tests into a parallel 'test-e2e' CI job?",
            default=True,
        )
        return True if answer is None else bool(answer)
    except EOFError:
        return True


def prompt_deployment_targets(
    targets: Sequence[DeploymentTarget],
    *,
    non_interactive: bool = False,
) -> list[DeploymentTarget]:
    """
    Prompt user to confirm/select deployment targets when 2+ platforms are detected.
    Distinguishes abort (None -> keep all) from explicit empty selection ([] -> []).
    """
    if non_interactive or not is_interactive_tty() or len(targets) < 2:
        return list(targets)

    seen_platforms: set[str] = set()
    options: list[tuple[str, str]] = []
    for target in targets:
        platform_key = target.platform.lower()
        if platform_key in seen_platforms:
            continue
        seen_platforms.add(platform_key)
        options.append(
            (f"{target.platform} ({target.config_file}, project: {target.project_id or 'auto'})", target.platform)
        )

    try:
        selected = _ask_checkbox(
            "Multiple cloud deployment targets detected. Select targets to synthesize:",
            options,
        )
        if selected is None:
            return list(targets)
        selected_set = {str(item).lower() for item in selected}
        return [t for t in targets if t.platform.lower() in selected_set]
    except EOFError:
        return list(targets)


def prompt_backing_services(
    services: Sequence[ServiceRequirement],
    *,
    non_interactive: bool = False,
) -> list[ServiceRequirement]:
    """
    Prompt user to confirm or exclude detected backing services when 2+ are present.
    Deduplicates choice values by service name cleanly.
    """
    if non_interactive or not is_interactive_tty() or len(services) < 2:
        return list(services)

    grouped: dict[str, tuple[str, list[int]]] = {}
    for svc in services:
        key = svc.name.lower()
        if key not in grouped:
            grouped[key] = (svc.name, sorted(set(svc.ports)))
        else:
            display_name, existing_ports = grouped[key]
            grouped[key] = (display_name, sorted(set(existing_ports) | set(svc.ports)))

    options: list[tuple[str, str]] = []
    for display_name, ports in grouped.values():
        ports_summary = ", ".join(str(p) for p in ports) if ports else "default"
        options.append((f"{display_name} (ports: {ports_summary})", display_name))

    try:
        selected = _ask_checkbox(
            "Multiple backing services detected. Select services to include:",
            options,
        )
        if selected is None:
            return list(services)
        selected_set = {str(item).lower() for item in selected}
        return [svc for svc in services if svc.name.lower() in selected_set]
    except EOFError:
        return list(services)


def prompt_k8s_generation(
    *,
    default: bool = True,
    non_interactive: bool = False,
) -> bool:
    """Prompt user whether to synthesize optional Kubernetes manifests when policy is unset."""
    if non_interactive or not is_interactive_tty():
        return default

    try:
        answer = _ask_confirm(
            "Container configuration detected without explicit Kubernetes policy. "
            "Generate Kubernetes manifests (k8s/)?",
            default=default,
        )
        return default if answer is None else bool(answer)
    except EOFError:
        return default


def prompt_install_hooks(*, non_interactive: bool = False) -> bool:
    """
    Prompt user whether to install the Git pre-commit hook during interactive 'hx init'.
    Always returns False in non-interactive or non-TTY modes so headless runs never mutate .git/hooks/.
    """
    if non_interactive or not is_interactive_tty():
        return False

    try:
        answer = _ask_confirm(
            "Git repository detected. Install an idempotent pre-commit hook running 'hx check'?",
            default=True,
        )
        return False if answer is None else bool(answer)
    except EOFError:
        return False


def collect_e2e_signals(context: ProjectContext) -> tuple[list[str], list[str]]:
    """Collect deduplicated unit and E2E test runner names across languages and monorepo packages."""
    unit_runners: list[str] = []
    e2e_runners: list[str] = []

    sources: list[LanguageContext | MonorepoPackage] = [*context.languages, *context.monorepo_packages]
    for source in sources:
        if source.unit_test_runner and source.unit_test_runner not in unit_runners:
            unit_runners.append(source.unit_test_runner)
        if source.e2e_test_runner and source.e2e_test_runner not in e2e_runners:
            e2e_runners.append(source.e2e_test_runner)

    return unit_runners, e2e_runners


def resolve_context_ambiguities(
    context: ProjectContext,
    *,
    include_k8s: bool,
    k8s_policy_explicit: bool,
    services_policy_explicit: bool,
    non_interactive: bool = False,
    e2e_prompt: Callable[..., bool] | None = None,
    targets_prompt: Callable[..., list[DeploymentTarget]] | None = None,
    services_prompt: Callable[..., list[ServiceRequirement]] | None = None,
    k8s_prompt: Callable[..., bool] | None = None,
) -> tuple[ProjectContext, bool]:
    """
    Resolve codebase ambiguities interactively (or deterministically in non-interactive/non-TTY modes)
    on a deep-copied ProjectContext without stripping SEC-03 deployment_secrets protections.
    """
    resolved = context.model_copy(deep=True)

    e2e_fn = e2e_prompt or prompt_e2e_split
    targets_fn = targets_prompt or prompt_deployment_targets
    services_fn = services_prompt or prompt_backing_services
    k8s_fn = k8s_prompt or prompt_k8s_generation

    unit_runners, e2e_runners = collect_e2e_signals(resolved)
    if unit_runners and e2e_runners:
        resolved.split_e2e_jobs = bool(e2e_fn(unit_runners, e2e_runners, non_interactive=non_interactive))

    if len(resolved.deployment_targets) >= 2:
        # Preserve resolved.deployment_secrets untouched so SEC-03 isolation holds even for deselected targets.
        resolved.deployment_targets = list(targets_fn(resolved.deployment_targets, non_interactive=non_interactive))

    if not services_policy_explicit and len(resolved.services) >= 2:
        resolved.services = list(services_fn(resolved.services, non_interactive=non_interactive))

    resolved_include_k8s = include_k8s
    if include_k8s and not k8s_policy_explicit and resolved.containers and not resolved.k8s_skip_reason:
        resolved_include_k8s = bool(k8s_fn(default=include_k8s, non_interactive=non_interactive))

    return resolved, resolved_include_k8s
