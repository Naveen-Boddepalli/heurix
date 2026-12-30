"""
Heurix CLI (hx): Deterministic Codebase Scanner & YAML Synthesizer.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from heurix import __version__
from heurix.core.context import ProjectContext
from heurix.core.drift import DriftDetector, DriftFinding
from heurix.core.hooks import install_pre_commit_hook
from heurix.core.lockfile import LOCK_COMMAND, LOCKFILE_PATH, LockfileError, load_lockfile, workflow_action_refs
from heurix.core.merger import SmartMerger, YamlSyntaxError
from heurix.core.pinning import WORKFLOWS_DIR, pin_workflows, workflow_files
from heurix.core.policy import HeurixPolicy
from heurix.core.security import RULES as SECURITY_RULES
from heurix.core.security import audit_workflows
from heurix.core.validator import PreflightValidator
from heurix.core.yamlstyle import prefer_double_quotes
from heurix.detectors import K8S_NO_INTENT, analyze_repository
from heurix.synthesizers import synthesize_all
from heurix.synthesizers.templating import TemplateError
from heurix.ui.cliparse import CommandLine, option
from heurix.ui.console import (
    print_banner,
    print_explain_tree,
    print_summary_table,
    print_validation_warnings,
)
from heurix.ui.differ import resolve_diff_style, show_diff
from heurix.ui.prompts import (
    prompt_backing_services,
    prompt_conflict_resolution,
    prompt_deployment_targets,
    prompt_e2e_split,
    prompt_install_hooks,
    prompt_k8s_generation,
    resolve_context_ambiguities,
)
from heurix.ui.report import REPORT_FORMATS, render_json, render_markdown, render_sarif
from heurix.ui.terminal import Console, Panel, escape

console = Console()
# Diagnostics go here when stdout carries a machine-readable report.
err_console = Console(stderr=True)


class Exit(SystemExit):
    """Stop the current command with an exit code (0 = success)."""

    def __init__(self, code: int = 0) -> None:
        super().__init__(code)


def resolve_safe_path(base_dir: Path, rel_path: str | Path) -> Path:
    """
    Resolve rel_path against base_dir and verify strict containment within base_dir.
    Raises ValueError on any path traversal or symlink escape attempt.
    """
    base_resolved = base_dir.resolve()
    target_resolved = (base_resolved / rel_path).resolve()
    if not target_resolved.is_relative_to(base_resolved):
        raise ValueError(
            f"Path traversal security violation: path '{rel_path}' resolves outside repository root '{base_dir}'"
        )
    return target_resolved


def _resolve_or_exit(repo_path: Path, rel_path: str | Path) -> Path:
    """Resolve a repository-relative target path or display an error panel and exit(1)."""
    try:
        return resolve_safe_path(repo_path, rel_path)
    except ValueError as e:
        console.print(
            Panel.fit(
                f"[bold red]Security Error:[/bold red] {e}",
                title="Path Traversal Blocked",
                border_style="red",
            )
        )
        raise Exit(1) from e


def _resolve_repo_dir_or_exit(path: str) -> Path:
    """Resolve `path` to an existing directory or exit with code 1 and a clear error."""
    repo_path = Path(path).resolve()
    if not repo_path.exists():
        console.print(f"[bold red]Error:[/bold red] Directory '{path}' does not exist.")
        raise Exit(1)
    if not repo_path.is_dir():
        console.print(f"[bold red]Error:[/bold red] '{path}' is not a directory.")
        raise Exit(1)
    return repo_path


def _synthesize_or_exit(
    context: ProjectContext,
    *,
    include_k8s: bool,
    include_dependabot: bool,
    out: Console | None = None,
) -> dict[str, str]:
    """Run synthesize_all() and exit cleanly with code 1 on template errors and SEC-01 path ValueErrors."""
    try:
        return synthesize_all(
            context,
            include_k8s=include_k8s,
            include_dependabot=include_dependabot,
        )
    except TemplateError as e:
        (out or console).print(f"[bold red]Template error:[/bold red] {escape(str(e))}")
        raise Exit(1) from e
    except ValueError as e:
        (out or console).print(
            Panel.fit(
                f"[bold red]Security Error:[/bold red] {escape(str(e))}",
                title="Template / Path Security Error",
                border_style="red",
            )
        )
        raise Exit(1) from e


def _nothing_detected(context: ProjectContext) -> str | None:
    """
    Why there's nothing to generate or check, or None when there is.

    `generate` and `check` share this, so `check` doesn't demand files that `generate` refuses
    to write. It names what it found instead of saying there's no code.
    """
    if context.languages or context.containers:
        return None
    if context.unsupported_markers:
        found = ", ".join(context.unsupported_markers)
        return f"Found {found}; Heurix doesn't support that yet, so there is no CI to generate or check."
    return "No language manifests, test files or Dockerfiles detected in repository."


def _no_ci_reason(context: ProjectContext) -> str:
    """Why `generate` writes no CI workflow although it found something (a Dockerfile, say)."""
    if context.existing_node_ci:
        return f"Keeping {context.existing_node_ci} unchanged. It already runs node --test on push and pull_request."
    if context.unsupported_markers:
        found = ", ".join(context.unsupported_markers)
        return f"No CI workflow: found {found}, which Heurix doesn't support yet, and no language it can build or test."
    return "No CI workflow: no language Heurix can build or test was found."


def _print_context_warnings(context: ProjectContext, out: Console | None = None) -> None:
    """Show problems found while scanning (bad manifests, invalid policy)."""
    for warning in context.warnings:
        (out or console).print(f"[yellow]⚠ Warning:[/yellow] {escape(warning)}")


def _print_version() -> None:
    console.print(f"[bold cyan]Heurix (hx)[/bold cyan] version [green]{__version__}[/green]")


app = CommandLine("hx", help="Deterministic Codebase Scanner & Automated YAML Synthesizer.", version=_print_version)


def _run_generate(
    *,
    path: str = ".",
    explain: bool = True,
    dry_run: bool = False,
    diff: bool = False,
    yes: bool = False,
    non_interactive: bool = False,
    k8s: bool = True,
    side_by_side: bool = False,
    diff_style: str = "unified",
    strict: bool = False,
    allow_empty: bool = False,
    k8s_by_default: bool = True,
) -> None:
    """Core generate/diff workflow shared by `hx`, `hx generate`, `hx diff` and `hx fix`.

    `k8s_by_default` decides Kubernetes manifests when .heurix.toml doesn't set include_k8s:
    `generate` writes them, while `fix` follows `hx check`, which only checks them on request.
    """
    effective_diff_style = ("side-by-side" if side_by_side else (diff_style or "unified")).strip().lower()
    try:
        resolve_diff_style(effective_diff_style)
    except ValueError as e:
        console.print(
            Panel.fit(
                f"[bold red]Invalid Diff Style:[/bold red] {escape(str(e))}",
                title="Invalid Argument",
                border_style="red",
            )
        )
        raise Exit(1) from e

    print_banner()

    repo_path = _resolve_repo_dir_or_exit(path)

    # 1. Scan and analyze repository into ProjectContext IR
    with console.status("[bold cyan]Scanning repository and running heuristic detectors...[/bold cyan]"):
        context = analyze_repository(repo_path)

    # 2. Render explain reasoning tree if requested
    if explain:
        print_explain_tree(context)
    elif context.warnings:
        _print_context_warnings(context)

    # 3. Guard against empty / no-code repository
    nothing = _nothing_detected(context)
    if nothing and not allow_empty:
        console.print(
            Panel.fit(
                f"[yellow]{escape(nothing)}[/yellow]\n"
                "[dim]Refusing to generate empty workflows. Pass --allow-empty to override.[/dim]",
                title="Nothing to Generate" if context.unsupported_markers else "Empty Repository",
                border_style="yellow",
            )
        )
        return

    # 4. Resolve policy and interactive ambiguities
    policy = HeurixPolicy.from_raw(context.policy_config)
    include_dependabot = policy.ci.include_dependabot
    include_k8s = (policy.ci.include_k8s if policy.ci.include_k8s is not None else k8s_by_default) if k8s else False
    headless = yes or non_interactive

    if not headless:
        context, include_k8s = resolve_context_ambiguities(
            context,
            include_k8s=include_k8s,
            k8s_policy_explicit=(not k8s or policy.ci.include_k8s is not None),
            services_policy_explicit=bool(policy.services.exclude),
            non_interactive=headless,
            e2e_prompt=prompt_e2e_split,
            targets_prompt=prompt_deployment_targets,
            services_prompt=prompt_backing_services,
            k8s_prompt=prompt_k8s_generation,
        )

    # 4. Synthesize YAML outputs
    synthesized = _synthesize_or_exit(
        context,
        include_k8s=include_k8s,
        include_dependabot=include_dependabot,
    )
    if not any(path.startswith(".github/workflows/") for path in synthesized):
        console.print(f"[yellow]{escape(_no_ci_reason(context))}[/yellow]")
    if include_k8s and context.k8s_skip_reason and not any(path.startswith("k8s/") for path in synthesized):
        if context.k8s_skip_reason == K8S_NO_INTENT:
            console.print(
                "[dim]No Kubernetes manifests: nothing in the repository asks for them. Add a \\[kubernetes] "
                "section or `include_k8s = true` under \\[ci] in .heurix.toml to generate k8s/.[/dim]"
            )
        else:
            console.print(
                f"[yellow]No Kubernetes manifests: {escape(context.k8s_skip_reason)}.[/yellow] "
                "[dim]Add a \\[kubernetes] section to .heurix.toml to generate them anyway.[/dim]"
            )
    if not synthesized:
        return

    # Validate repository boundary containment for all candidate output paths before validation or I/O
    for rel_path in synthesized:
        _resolve_or_exit(repo_path, rel_path)

    # 5. Granular Pre-Flight Validation
    validator = PreflightValidator()
    outcome = validator.validate_batch(synthesized, strict=strict)

    if outcome.has_critical_errors:
        for rel_path, errors in outcome.critical_errors.items():
            console.print(f"[bold red]Validation failed for '{escape(rel_path)}':[/bold red]")
            for err in errors:
                console.print(f"  [red]✖ {escape(err)}[/red]")
        console.print("[bold red]Pre-flight validation failed. Aborting write to protect repository.[/bold red]")
        raise Exit(1)

    if outcome.has_warnings:
        print_validation_warnings(outcome.optional_warnings)
        synthesized = dict(outcome.valid_files)
        if not synthesized:
            console.print(
                "[yellow]No valid configurations remain after excluding optional manifests with warnings.[/yellow]"
            )
            return

    def _render_diff(rel_path: str, old_text: str, new_text: str) -> None:
        if effective_diff_style == "unified":
            show_diff(rel_path, old_text, new_text)
        else:
            show_diff(rel_path, old_text, new_text, style=effective_diff_style)

    # 6. Diff preview or smart merge
    merger = SmartMerger(
        authoritative_trigger_paths=policy.ci.has_path_filters,
        policy_pinned_actions=[*policy.ci.action_versions, *policy.ci.action_shas],
        harden=policy.ci.harden,
    )
    files_to_write: dict[str, str] = {}
    non_destructive = policy.engine.non_destructive
    try:
        lock = load_lockfile(repo_path)
    except LockfileError:
        lock = None  # `hx check` reports an unreadable lockfile

    def _warn_unlocked(rel_path: str, content: str) -> None:
        if not lock or not lock.covers(rel_path):
            return
        unlocked = lock.missing(rel_path, workflow_action_refs(merger.yaml.load(content)))
        if unlocked:
            console.print(
                f"[yellow]⚠ {escape(rel_path)} is in {LOCKFILE_PATH}, which has no entry for: "
                f"{escape(', '.join(unlocked))}[/yellow]"
            )
            console.print(
                f"  [dim]After writing, run '{LOCK_COMMAND}' and commit the lockfile, or the workflow "
                "fails at job start.[/dim]"
            )

    for rel_path, new_content in synthesized.items():
        target_file = _resolve_or_exit(repo_path, rel_path)
        if target_file.exists():
            existing_content = target_file.read_text(encoding="utf-8", errors="replace")
            merger.locked_action_refs = lock.locked_refs(rel_path) if lock and lock.covers(rel_path) else None
            try:
                merged_content = merger.merge_yaml(existing_content, new_content) if non_destructive else new_content
                if context.yaml_double_quotes:
                    # The merger writes changed values in ruamel's single quotes.
                    merged_content = prefer_double_quotes(merged_content, frozenset(existing_content.split("\n")))
            except YamlSyntaxError as e:
                console.print(
                    Panel.fit(
                        f"[bold red]YAML Syntax Error in '{rel_path}':[/bold red]\n{e}\n"
                        "[dim]Fix the malformed YAML file or set non_destructive = false in .heurix.toml.[/dim]",
                        title="Merge Aborted",
                        border_style="red",
                    )
                )
                raise Exit(1) from e

            if non_destructive and merger.replaced:
                console.print(f"[yellow]⚠ {rel_path}: these existing values will be replaced:[/yellow]")
                for note in merger.replaced:
                    console.print(f"  [yellow]•[/yellow] {escape(note)}")
                console.print(
                    "  [dim]To keep your version, add '# @heurix:preserve' to the end of "
                    "that key's line (or on the line above a step).[/dim]"
                )

            if non_destructive and merger.kept:
                console.print(f"[yellow]⚠ {escape(rel_path)}: kept as you wrote it:[/yellow]")
                for note in merger.kept:
                    console.print(f"  [yellow]•[/yellow] {escape(note)}")
                console.print(
                    "  [dim]To keep a job or key as it is without this notice, add '# @heurix:preserve' "
                    "on the line above the job's key or at the end of the key's line.[/dim]"
                )

            if non_destructive and merger.retired:
                console.print(
                    f"[yellow]⚠ {escape(rel_path)}: generated jobs or steps renamed or no longer needed:[/yellow]"
                )
                for note in merger.retired:
                    console.print(f"  [yellow]•[/yellow] {escape(note)}")
                console.print(
                    "  [dim]To keep a job or step exactly as it is, add '# @heurix:preserve' on the line "
                    "above its key or step.[/dim]"
                )

            if non_destructive and merger.hardened:
                console.print(f"[cyan]🔒 {escape(rel_path)}: adding hardening ({escape('[ci]')} harden = true):[/cyan]")
                for note in merger.hardened:
                    console.print(f"  [cyan]•[/cyan] {escape(note)}")
                console.print(
                    "  [dim]A job that needs more access (pushing, commenting, deploying) can set its own "
                    "'permissions:' block.[/dim]"
                )

            _warn_unlocked(rel_path, merged_content)

            if diff:
                _render_diff(rel_path, existing_content, merged_content)

            if not dry_run and not headless:
                while True:
                    choice = prompt_conflict_resolution(rel_path, non_interactive=headless)
                    if choice == "diff":
                        _render_diff(rel_path, existing_content, merged_content)
                        continue
                    break

                if choice == "skip":
                    console.print(f"[dim]Skipped {rel_path}[/dim]")
                    continue
                elif choice == "backup":
                    backup_path = _resolve_or_exit(repo_path, f"{rel_path}.bak")
                    shutil.copyfile(target_file, backup_path)
                    console.print(f"[green]Backup created at {backup_path.name}[/green]")

            files_to_write[rel_path] = merged_content
        else:
            _warn_unlocked(rel_path, new_content)
            if diff:
                _render_diff(rel_path, "", new_content)
            files_to_write[rel_path] = new_content

    # 7. Summary Table
    print_summary_table(files_to_write, dry_run=dry_run)

    # 8. Write to disk if not dry_run
    if dry_run:
        console.print("\n[yellow]Dry run completed. No files were written to disk.[/yellow]")
        return

    for rel_path, content in files_to_write.items():
        dest = _resolve_or_exit(repo_path, rel_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        console.print(f"[bold green]✔ Written:[/bold green] [cyan]{rel_path}[/cyan]")

    console.print(
        Panel.fit(
            f"[bold green]Successfully synthesized {len(files_to_write)} file(s)![/bold green]\n"
            "[dim]Deterministic, schema-validated, and non-destructively merged.[/dim]",
            border_style="green",
        )
    )


@app.set_default
def main() -> None:
    """
    Heurix CLI (alias: hx). Run 'hx generate' to scan and synthesize YAML configs.
    """
    # Default behavior when running 'hx' without subcommand
    _run_generate(
        path=".",
        explain=True,
        dry_run=False,
        diff=False,
        yes=False,
        non_interactive=False,
        k8s=True,
        side_by_side=False,
        diff_style="unified",
        strict=False,
    )


@app.command(
    option("path", "--path", "-p", value=True, help="Root directory of the repository to scan."),
    option("explain", "--explain", off=["--no-explain"], help="Show step-by-step heuristic reasoning log."),
    option("dry_run", "--dry-run", help="Preview synthesized files without writing to disk."),
    option("diff", "--diff", "-d", help="Show terminal diff of proposed changes."),
    option("yes", "--yes", "-y", help="Non-interactive mode (auto-apply without prompts)."),
    option("non_interactive", "--non-interactive", help="Disable interactive prompts and use deterministic defaults."),
    option("k8s", "--k8s", off=["--no-k8s"], help="Synthesize Kubernetes manifests if containerized."),
    option("side_by_side", "--side-by-side", help="Render side-by-side diff tables."),
    option("diff_style", "--diff-style", value=True, help="Diff style: unified, side-by-side, or auto."),
    option("strict", "--strict", help="Treat optional manifest validation warnings as fatal errors."),
    option(
        "allow_empty",
        "--allow-empty",
        help="Allow generating workflow scaffolding even if no code or manifests are detected.",
    ),
)
def generate(
    path: str = ".",
    explain: bool = True,
    dry_run: bool = False,
    diff: bool = False,
    yes: bool = False,
    non_interactive: bool = False,
    k8s: bool = True,
    side_by_side: bool = False,
    diff_style: str = "unified",
    strict: bool = False,
    allow_empty: bool = False,
) -> None:
    """
    Scan codebase and synthesize deterministic CI/CD and infrastructure YAML files.
    """
    _run_generate(
        path=path,
        explain=explain,
        dry_run=dry_run,
        diff=diff,
        yes=yes,
        non_interactive=non_interactive,
        k8s=k8s,
        side_by_side=side_by_side,
        diff_style=diff_style,
        strict=strict,
        allow_empty=allow_empty,
    )


@app.command(
    option("path", "--path", "-p", value=True, help="Root directory of repository."),
    option("k8s", "--k8s", off=["--no-k8s"], help="Include Kubernetes manifests."),
    option("side_by_side", "--side-by-side", help="Render side-by-side diff tables."),
    option("diff_style", "--diff-style", value=True, help="Diff style: unified, side-by-side, or auto."),
)
def diff(
    path: str = ".",
    k8s: bool = True,
    side_by_side: bool = False,
    diff_style: str = "unified",
) -> None:
    """
    Compare current repository state with synthesized configs without writing changes.
    """
    _run_generate(
        path=path,
        explain=False,
        dry_run=True,
        diff=True,
        yes=True,
        non_interactive=True,
        k8s=k8s,
        side_by_side=side_by_side,
        diff_style=diff_style,
        strict=False,
    )


@app.command(
    option("path", "--path", "-p", value=True, help="Root directory of repository."),
    option(
        "security",
        "--security",
        help="Also audit every workflow for security issues (permissions, unpinned actions, injection).",
    ),
    option(
        "output_format",
        "--format",
        "-f",
        value=True,
        help="Report format: text, json, sarif (for GitHub code scanning) or markdown (for PR comments).",
    ),
)
def check(
    path: str = ".",
    security: bool = False,
    output_format: str = "text",
) -> None:
    """
    Continuous drift detection: verifies whether existing YAML configs match codebase requirements.
    Exits with code 1 if drift (or, with --security, a security issue) is found.
    """
    output_format = output_format.lower()
    if output_format not in REPORT_FORMATS:
        err_console.print(
            f"[red]Unknown --format '{escape(output_format)}'. Use one of: {', '.join(REPORT_FORMATS)}.[/red]"
        )
        raise Exit(2)
    # Keep stdout for the report itself in json/sarif mode.
    out = console if output_format == "text" else err_console

    repo_path = _resolve_repo_dir_or_exit(path)
    context = analyze_repository(repo_path)
    if context.policy_error:
        # A drift gate that silently drops the policy reports misleading results.
        out.print(
            Panel.fit(
                f"[bold red]Error:[/bold red] {escape(context.policy_error)}\n"
                "[dim]Fix .heurix.toml so 'hx check' can apply your policy.[/dim]",
                title="Invalid Policy",
                border_style="red",
            )
        )
        raise Exit(1)
    _print_context_warnings(context, out)
    policy = HeurixPolicy.from_raw(context.policy_config)
    nothing = _nothing_detected(context)
    findings: list[DriftFinding] = []
    if nothing:
        # The same guard as `generate`: there is nothing Heurix would write, so nothing drifts.
        out.print(f"[yellow]{escape(nothing)}[/yellow] [dim]Skipping drift checks.[/dim]")
    else:
        synthesized = _synthesize_or_exit(
            context,
            include_k8s=bool(policy.ci.include_k8s),
            include_dependabot=policy.ci.include_dependabot,
            out=out,
        )
        findings = DriftDetector(repo_path).check_drift(context, synthesized)
    if security:
        findings.extend(audit_workflows(repo_path))

    if output_format == "json":
        print(render_json(findings))
    elif output_format == "sarif":
        print(render_sarif(findings))
    elif output_format == "markdown":
        print(render_markdown(findings, security=security, skipped=nothing), end="")
    else:
        _print_findings_text(findings, security=security, drift_checked=not nothing)
    raise Exit(1 if findings else 0)


def _print_findings_text(findings: list[DriftFinding], *, security: bool, drift_checked: bool = True) -> None:
    if not findings and not drift_checked:
        if security:
            console.print("[bold green]✔ No security issues found.[/bold green]")
        return
    if not findings:
        extra = ", and no security issues were found" if security else ""
        console.print(
            f"[bold green]✔ Zero Drift Detected:[/bold green] CI/CD workflows are completely synchronized "
            f"with the codebase{extra}!"
        )
        return
    drift = [f for f in findings if f.rule_id not in SECURITY_RULES]
    audit = [f for f in findings if f.rule_id in SECURITY_RULES]
    if drift:
        console.print(f"[bold yellow]⚠️ Drift Detected ({len(drift)} issue(s)):[/bold yellow]\n")
        for f in drift:
            _print_finding(f)
    if audit:
        console.print(f"[bold yellow]🔒 Security Findings ({len(audit)} issue(s)):[/bold yellow]\n")
        for f in audit:
            _print_finding(f)
        console.print("[dim]Silence a finding you accept with '# hx: ignore[<rule-id>]' on the flagged line.[/dim]")


def _print_finding(f: DriftFinding) -> None:
    color = "red" if f.severity == "ERROR" else "yellow"
    where = f"{f.file_path}:{f.line}" if f.line else f.file_path
    tag = "" if f.rule_id == "drift" else f" [dim]{escape('[' + f.rule_id + ']')}[/dim]"
    console.print(f"[{color}][bold]{escape(where)}:[/bold] {escape(f.issue)}[/{color}]{tag}")
    console.print(f"  [dim]↳ Recommendation: {escape(f.recommendation)}[/dim]\n")


@app.command(
    option("path", "--path", "-p", value=True, help="Root directory of repository."),
    option("diff", "--diff", "-d", help="Show a diff of the changes written."),
)
def fix(
    path: str = ".",
    diff: bool = False,
) -> None:
    """
    Write the changes 'hx check' asks for, without prompts: the same files and policy it checks.
    """
    _run_generate(
        path=path,
        explain=False,
        diff=diff,
        yes=True,
        non_interactive=True,
        k8s_by_default=False,
    )


@app.command(
    option("path", "--path", "-p", value=True, help="Root directory of repository."),
    option("dry_run", "--dry-run", help="Show what would be pinned without writing files."),
)
def pin(
    path: str = ".",
    dry_run: bool = False,
) -> None:
    """
    Pin workflow actions to full commit SHAs (uses: x@v7 -> uses: x@<sha>  # v7).
    Resolves refs with 'git ls-remote' against github.com; this is Heurix's only online command.
    """
    repo_path = _resolve_repo_dir_or_exit(path)
    if (repo_path / LOCKFILE_PATH).is_file():
        console.print(
            f"[yellow]This repository uses a workflow lockfile ({LOCKFILE_PATH}).[/yellow] "
            f"Pins live there, so run '{LOCK_COMMAND}' instead of 'hx pin'."
        )
        raise Exit(1)
    if not workflow_files(repo_path):
        console.print(f"[dim]No workflows found under {WORKFLOWS_DIR}/; nothing to pin.[/dim]")
        raise Exit(0)

    with console.status("Resolving action refs with git ls-remote..."):
        result = pin_workflows(repo_path)

    for change in result.changes:
        console.print(
            f"[green]{change.file_path}:{change.line}[/green] {escape(change.action)}@{escape(change.ref)} "
            f"[dim]→[/dim] {change.sha}"
        )
    for file_path, line, reason in result.skipped:
        console.print(f"[dim]{file_path}:{line} skipped {escape(reason)}[/dim]")
    for file_path, line, error in result.failures:
        console.print(f"[red]{file_path}:{line} {escape(error)}[/red]")

    if not dry_run:
        for rel_path, text in result.updated_files.items():
            _resolve_or_exit(repo_path, rel_path).write_text(text, encoding="utf-8")

    pinned = len(result.changes)
    files = len(result.updated_files)
    if pinned == 0 and not result.failures:
        console.print("[bold green]✔ Every action is already pinned to a commit SHA.[/bold green]")
    elif dry_run:
        console.print(f"\n[bold]Dry run:[/bold] would pin {pinned} action ref(s) in {files} file(s).")
    else:
        console.print(f"\n[bold green]✔ Pinned {pinned} action ref(s) in {files} file(s).[/bold green]")
    if result.failures:
        console.print(
            f"[bold red]{len(result.failures)} ref(s) could not be resolved and were left as they are.[/bold red]"
        )
        raise Exit(1)


@app.command(
    option("path", "--path", "-p", value=True, help="Root directory of repository."),
)
def scan(
    path: str = ".",
) -> None:
    """
    Scan codebase and output the strongly-typed ProjectContext Intermediate Representation (IR).
    """
    repo_path = _resolve_repo_dir_or_exit(path)
    context = analyze_repository(repo_path)
    report = context.model_dump_json(indent=2)
    try:
        report.encode(sys.stdout.encoding or "utf-8")
    except UnicodeEncodeError:
        # Escape instead of replacing, so names survive in the JSON.
        print(json.dumps(json.loads(report), indent=2))
    else:
        console.print_json(report)


@app.command(
    option("path", "--path", "-p", value=True, help="Root directory of repository."),
    option(
        "hooks", "--hooks", off=["--no-hooks"], help="Install an idempotent Git pre-commit hook running 'hx check'."
    ),
    option("yes", "--yes", "-y", help="Non-interactive mode (accept defaults without prompting)."),
    option("non_interactive", "--non-interactive", help="Disable interactive prompts."),
)
def init(
    path: str = ".",
    hooks: bool | None = None,
    yes: bool = False,
    non_interactive: bool = False,
) -> None:
    """
    Initialize a minimal .heurix.toml policy configuration for power users.
    """
    repo_path = Path(path).resolve()
    config_file = _resolve_or_exit(repo_path, ".heurix.toml")
    if config_file.exists():
        console.print("[yellow].heurix.toml already exists.[/yellow]")
    else:
        # Mirror the repo's current state: turning k8s on for a repo that has no
        # manifests would make `hx check` fail immediately on missing files.
        has_k8s = (repo_path / "k8s" / "deployment.yaml").is_file()
        content = """# Heurix Configuration Policy (.heurix.toml)
# Deterministic CI/CD, Dependabot, and Kubernetes policy configuration.

[engine]
runner = "ubuntu-latest"
non_destructive = true
# templates_dir = ".heurix/templates"  # your own Jinja2 templates; needs heurix[templates]

[ci]
include_dependabot = true
include_k8s = __INCLUDE_K8S__  # also controls whether `hx check` verifies k8s/ manifests
# include_deploy = true  # deploy jobs for detected Vercel, Firebase and Netlify targets
# default_branch = "main"  # trigger on this branch only (unset: main and master)
# pin_actions = true     # use the commit SHAs listed in [ci.action_shas]; run `hx pin` to pin every action
# harden = true          # add permissions, concurrency, job timeouts and persist-credentials: false to an existing ci.yml
# timeout_minutes = 60   # timeout-minutes for generated jobs
# paths_ignore = ["docs/**", "**/*.md"]  # skip CI when only these files change
# paths = ["src/**", "tests/**"]         # run CI only for these files (replaces the monorepo filter)
# workflow = "tests.yml"  # the CI workflow's file name in .github/workflows, if it isn't ci.yml
#
# [ci.action_shas]
# "actions/checkout" = "<40-char-commit-sha>"
#
# [ci.runners]
# test-apps-web = "ubuntu-24.04-arm"
# deploy_vercel = "ubuntu-latest"
#
# [[ci.steps.pre_test]]
# name = "Pre-test check"
# run = "echo Running pre-test hooks"
#
# [[ci.steps.post_test]]
# name = "Post-test cleanup"
# run = "echo Done"

[overrides]
# Force specific runtime versions if desired:
# python = "3.12"
# node = "20.x"

# [matrix]
# os = ["ubuntu-latest", "macos-latest"]
# python = ["3.11", "3.12"]

# [jobs.test]  # Also supports any [jobs.<id>]
# runner = "ubuntu-latest"
# [[jobs.test.pre_steps]]
# name = "Job pre-step"
# run = "echo pre"
# [[jobs.test.post_steps]]
# name = "Job post-step"
# run = "echo post"

# [services]
# exclude = ["redis"]

# [env]
# APP_ENV = "ci"

# [secrets]
# test = ["TEST_API_TOKEN"]
# deploy = ["VERCEL_TOKEN"]

# [linters]
# enabled = true
# python = true
# node = true
# go = true
# rust = true
# cpp = true

# [kubernetes]  # Alias: [k8s]
# replicas = 2
# namespace = "production"
# image = "my-app:latest"
# port = 8000
# run_as_user = 10001  # when the Dockerfile's USER is a name, not a UID
# service_type = "ClusterIP"  # ClusterIP | NodePort | LoadBalancer
#
# [kubernetes.resources.requests]
# cpu = "100m"
# memory = "256Mi"
#
# [kubernetes.resources.limits]
# cpu = "500m"
# memory = "512Mi"
#
# [kubernetes.liveness_probe]
# enabled = true
# type = "httpGet"  # httpGet | tcpSocket | exec
# path = "/health"
# initial_delay_seconds = 15
# period_seconds = 10
#
# [kubernetes.readiness_probe]
# enabled = true
# type = "httpGet"
# path = "/health"
# initial_delay_seconds = 5
# period_seconds = 10
#
# [kubernetes.hpa]
# enabled = true
# min_replicas = 2
# max_replicas = 10
# target_cpu_utilization = 80
"""
        content = content.replace("__INCLUDE_K8S__", "true" if has_k8s else "false")
        config_file.write_text(content, encoding="utf-8")
        console.print("[bold green]✔ Initialized .heurix.toml policy file.[/bold green]")

    headless = yes or non_interactive
    install_hooks = False
    if hooks is False:
        install_hooks = False
    elif hooks is True:
        install_hooks = True
    else:
        raw_git = repo_path / ".git"
        if raw_git.exists() or raw_git.is_symlink():
            git_entry = _resolve_or_exit(repo_path, ".git")
            if git_entry.is_dir() and not headless:
                install_hooks = bool(prompt_install_hooks(non_interactive=False))

    if install_hooks:
        try:
            hook_result = install_pre_commit_hook(repo_path, resolve_safe_path)
        except ValueError as e:
            console.print(
                Panel.fit(
                    f"[bold red]Security Error:[/bold red] {e}",
                    title="Path Traversal Blocked",
                    border_style="red",
                )
            )
            raise Exit(1) from e

        if hook_result.status == "created":
            console.print(
                f"[bold green]✔ Installed pre-commit hook:[/bold green] [cyan]{escape(str(hook_result.hook_path))}[/cyan]"
            )
        elif hook_result.status == "updated":
            console.print(
                f"[bold green]✔ Updated pre-commit hook:[/bold green] [cyan]{escape(str(hook_result.hook_path))}[/cyan]"
            )
        elif hook_result.status == "unchanged":
            console.print(
                f"[green]✔ Pre-commit hook already up to date:[/green] [cyan]{escape(str(hook_result.hook_path))}[/cyan]"
            )
        elif hook_result.status == "skipped_no_git":
            console.print(f"[yellow]⚠ {escape(hook_result.message)}[/yellow]")
        elif hook_result.status == "error":
            border = "red" if hooks is True else "yellow"
            title = "Pre-Commit Hook Error" if hooks is True else "Pre-Commit Hook Warning"
            console.print(
                Panel.fit(
                    f"[bold {border}]{title}:[/bold {border}] {escape(hook_result.message)}",
                    title=title,
                    border_style=border,
                )
            )
            if hooks is True:
                raise Exit(1)


if __name__ == "__main__":
    app()
