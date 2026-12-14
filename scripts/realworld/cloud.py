"""Run the CI that ``hx generate`` writes on GitHub Actions, in private scratch repositories.

run.py only reads the generated workflows. This pushes them, so Actions shows whether they pass:

    python scripts/realworld/cloud.py push      # create or update the scratch repos; starts the runs
    python scripts/realworld/cloud.py status    # one line per repo
    python scripts/realworld/cloud.py collect   # job results, failed steps and logs, scorecard
    python scripts/realworld/cloud.py archive   # make the scratch repos read-only

``push`` takes each repository in cloud.txt at the commit repos.txt pins, removes its CI workflow and
dependabot.yml, runs ``hx generate`` (with ``[ci] include_deploy = false`` unless the repo has a
.heurix.toml, since deploy jobs need the project's own secrets), and keeps only the generated CI
workflow: the upstream's other workflows would also run, use minutes and fail without their secrets,
and dependabot.yml would make Dependabot open pull requests. The result is pushed as one commit with
no upstream history to ``<you>/hx-e2e-<owner>-<repo>`` (private, created if missing; an existing
one is force-pushed), on the branch the workflow's push trigger names.

Pushing creates repositories on the signed-in GitHub account and uses its Actions minutes, so it
asks first unless given ``--yes``. Use ``--dry-run`` to stage the commits without touching GitHub.
Pass the printed ``--manifest`` path to status or collect to follow one push.
State lives in ``<cache>/cloud/state.json``; ``collect`` writes ``<cache>/cloud/results/<time>/``.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from ruamel.yaml import YAML

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import (
    CI_NAMES,
    DEFAULT_CACHE,
    DEFAULT_REPOS,
    DEPENDABOT_NAMES,
    Repo,
    ensure_clone,
    find_named,
    read_repos,
)
from run import run as run_cmd

HERE = Path(__file__).resolve().parent
DEFAULT_LIST = HERE / "cloud.txt"
PREFIX = "hx-e2e-"
LOG_TAIL = 80


# ---------------------------------------------------------------------------------------------
# Pure helpers (tested without network)


def read_cloud_list(path: Path, pinned: list[Repo]) -> list[Repo]:
    """Repositories named in cloud.txt, with the commits repos.txt pins."""
    by_slug = {r.slug.lower(): r for r in pinned}
    repos = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        slug = raw.split("#", 1)[0].strip()
        if not slug:
            continue
        if slug.lower() not in by_slug:
            raise SystemExit(f"{path}:{lineno}: {slug} is not pinned in repos.txt")
        repos.append(by_slug[slug.lower()])
    return repos


def scratch_name(repo: Repo) -> str:
    return PREFIX + repo.slug.replace("/", "-").lower()


def keep_only_ci(root: Path) -> tuple[Path | None, list[str]]:
    """Delete everything in .github/workflows but the CI workflow, and dependabot.yml.

    Returns the CI workflow (None if there is none) and the removed paths, relative to root.
    """
    removed = []
    workflows = root / ".github" / "workflows"
    ci = find_named(workflows, CI_NAMES)
    if workflows.is_dir():
        for p in sorted(workflows.iterdir()):
            if p == ci:
                continue
            removed.append(p.relative_to(root).as_posix())
            shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink()
    dependabot = find_named(root / ".github", DEPENDABOT_NAMES)
    if dependabot is not None:
        removed.append(dependabot.relative_to(root).as_posix())
        dependabot.unlink()
    return ci, removed


def push_branch(workflow_text: str) -> str:
    """The first literal branch in the workflow's push trigger, else main."""
    data = YAML(typ="safe").load(workflow_text) or {}
    on = data.get("on", data.get(True)) if isinstance(data, dict) else None
    push = on.get("push") if isinstance(on, dict) else None
    branches = push.get("branches") if isinstance(push, dict) else None
    for b in branches or []:
        if isinstance(b, str) and not any(c in b for c in "*?[!"):
            return b
    return "main"


def _secs(start: str | None, end: str | None) -> float:
    if not start or not end:
        return 0.0
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    try:
        return max(0.0, (datetime.strptime(end, fmt) - datetime.strptime(start, fmt)).total_seconds())
    except ValueError:
        return 0.0


def summarize_jobs(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts, billed minutes (each job rounded up, as GitHub bills) and the failed step of each job."""
    out: dict[str, Any] = {"total": len(jobs), "success": 0, "failure": 0, "other": 0, "minutes": 0, "failed": []}
    for job in jobs:
        conclusion = job.get("conclusion") or job.get("status") or "unknown"
        if conclusion == "success":
            out["success"] += 1
        elif conclusion in ("failure", "timed_out", "cancelled"):
            out["failure"] += 1
            step = next(
                (s.get("name") for s in job.get("steps") or [] if s.get("conclusion") in ("failure", "timed_out")),
                None,
            )
            out["failed"].append(
                {"job": job.get("name"), "id": job.get("databaseId"), "conclusion": conclusion, "step": step}
            )
        else:
            out["other"] += 1
        secs = _secs(job.get("startedAt"), job.get("completedAt"))
        out["minutes"] += math.ceil(secs / 60) if secs else 0
    return out


def scorecard(rows: list[dict[str, Any]]) -> str:
    lines = [
        "| Repo | Run | Jobs passed | Failed job: step | Minutes | Upstream CI at this commit |",
        "|---|---|---|---|---|---|",
    ]
    total_minutes = 0
    for r in rows:
        s = r.get("summary") or {}
        total_minutes += s.get("minutes", 0)
        failed = "<br>".join(f"{f['job']}: {f['step'] or f['conclusion']}" for f in s.get("failed", [])) or "-"
        jobs = f"{s.get('success', 0)}/{s.get('total', 0)}" if s else "-"
        lines.append(
            f"| {r['slug']} | {r.get('run_conclusion') or r.get('run_status') or 'no run'} | {jobs} | {failed} | "
            f"{s.get('minutes', '-')} | {r.get('upstream') or '-'} |"
        )
    passed = sum(1 for r in rows if r.get("run_conclusion") == "success")
    lines += ["", f"{passed}/{len(rows)} runs passed; {total_minutes} billed minutes (jobs rounded up)."]
    return "\n".join(lines)


# ---------------------------------------------------------------------------------------------
# GitHub (gh CLI)


def gh(*args: str, check: bool = True, timeout: float = 300) -> str:
    result = run_cmd(["gh", *args], timeout=timeout)
    if check and result["rc"] != 0:
        raise RuntimeError(f"gh {' '.join(args)}: {result['err'].strip() or result['out'].strip()}")
    return str(result["out"])


def gh_json(*args: str) -> Any:
    return json.loads(gh(*args) or "null")


def load_state(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Readers should see only complete snapshots while a batch is being pushed.
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------------------------
# Commands


def stage(repo: Repo, args: argparse.Namespace, version: str) -> dict[str, Any]:
    """Build the commit to push in <cache>/cloud/stage/<name>; nothing touches GitHub here."""
    clone = ensure_clone(repo, args.cache)
    dest = args.cache / "cloud" / "stage" / repo.name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(clone, dest, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    for victim in (
        find_named(dest / ".github" / "workflows", CI_NAMES),
        find_named(dest / ".github", DEPENDABOT_NAMES),
    ):
        if victim is not None:
            victim.unlink()
    if not (dest / ".heurix.toml").exists():
        (dest / ".heurix.toml").write_text(
            "# Written by the heurix cloud end-to-end run: deploy jobs need the project's own secrets.\n"
            "[ci]\ninclude_deploy = false\n",
            encoding="utf-8",
        )
    gen = run_cmd([args.hx, "generate", "-y", "--non-interactive", "-p", str(dest)], timeout=args.timeout)
    if gen["rc"] != 0:
        raise RuntimeError(f"hx generate exited {gen['rc']}: {(gen['err'] or gen['out'])[-2000:]}")
    ci, removed = keep_only_ci(dest)
    if ci is None:
        raise RuntimeError("hx generate wrote no CI workflow")
    workflow = ci.read_text(encoding="utf-8")
    branch = push_branch(workflow)
    # An orphan push with no matching changed paths can leave CI untriggered.
    # Change only a comment in the scratch copy, never the generated jobs.
    if "    paths:" in workflow and ".github/workflows/**" in workflow:
        ci.write_text(workflow.rstrip("\n") + f"\n# Scratch comparison {uuid4().hex}\n", encoding="utf-8")

    sha = commit_all(dest, branch, f"heurix end-to-end run: {repo.slug}@{repo.sha[:12]} with {version}")
    return {"dir": str(dest), "branch": branch, "commit": sha, "workflow": ci.name, "removed": removed}


def commit_all(root: Path, branch: str, message: str) -> str:
    """Commit every file under root as the first commit of a new repository; returns its SHA.

    Files matching a .gitignore pattern are added too: upstream repos track some (redis tracks
    deps/jemalloc/configure under an ignored /configure), and the staged copy holds only tracked
    files plus what hx generate wrote. The user's global excludes file is ignored for the same reason.
    """
    git = ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "-c", "core.excludesFile=/dev/null"]
    for step in (["init", "-q", "-b", branch], ["add", "-A", "-f"], ["commit", "-q", "--no-verify", "-m", message]):
        r = run_cmd(git + step, timeout=600)
        if r["rc"] != 0:
            raise RuntimeError(f"git {step[0]} failed: {r['err'].strip()}")
    return str(run_cmd([*git, "rev-parse", "HEAD"])["out"]).strip()


def cmd_push(args: argparse.Namespace, repos: list[Repo]) -> int:
    version = run_cmd([args.hx, "--version"])["out"].strip()
    owner = None if args.dry_run else gh("api", "user", "-q", ".login").strip()
    if not args.dry_run and not args.yes:
        names = ", ".join(scratch_name(r) for r in repos)
        print(f"This creates or force-pushes {len(repos)} private repositories under {owner} ({names}),")
        print("and their workflows then run on GitHub Actions, using this account's minutes.")
        if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing pushed.")
            return 1
    state = load_state(args.state)
    batch: dict[str, Any] = {}
    manifest = args.state.parent / "manifests" / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}.json"
    if not args.dry_run:
        print(f"Use --manifest {manifest} with status and collect to follow only these commits.")
    failures = 0
    for repo in repos:
        try:
            staged = stage(repo, args, version)
        except RuntimeError as exc:
            print(f"  {repo.slug}: staging failed: {exc}")
            failures += 1
            continue
        if args.dry_run:
            print(
                f"  {repo.slug}: staged {staged['commit'][:12]} on {staged['branch']} in {staged['dir']} "
                f"(removed {len(staged['removed'])} file(s))"
            )
            continue
        target = f"{owner}/{scratch_name(repo)}"
        try:
            if run_cmd(["gh", "repo", "view", target, "--json", "name"])["rc"] != 0:
                gh(
                    "repo",
                    "create",
                    target,
                    "--private",
                    "--disable-wiki",
                    "--disable-issues",
                    "--description",
                    f"Scratch copy for a heurix CI test of {repo.slug}; not the upstream project.",
                )
            push = run_cmd(
                [
                    "git",
                    "-C",
                    staged["dir"],
                    "-c",
                    "credential.helper=",
                    "-c",
                    "credential.helper=!gh auth git-credential",
                    "push",
                    "-q",
                    "--force",
                    f"https://github.com/{target}.git",
                    f"HEAD:refs/heads/{staged['branch']}",
                ],
                timeout=900,
            )
            if push["rc"] != 0:
                raise RuntimeError(push["err"].strip())
        except RuntimeError as exc:
            print(f"  {repo.slug}: push failed: {exc}")
            failures += 1
            continue
        state[repo.name] = {
            "slug": repo.slug,
            "sha": repo.sha,
            "repo": target,
            "branch": staged["branch"],
            "commit": staged["commit"],
            "hx": version,
            "pushed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        batch[repo.name] = state[repo.name]
        save_state(manifest, batch)
        save_state(args.state, state)
        print(f"  {repo.slug}: pushed {staged['commit'][:12]} to https://github.com/{target} ({staged['branch']})")
    return 1 if failures else 0


def latest_run(entry: dict[str, Any]) -> dict[str, Any] | None:
    runs = gh_json(
        "run",
        "list",
        "-R",
        entry["repo"],
        "--commit",
        entry["commit"],
        "--limit",
        "20",
        "--json",
        "databaseId,status,conclusion,workflowName,event,url",
    )
    pushes = [r for r in runs or [] if r.get("event") == "push"]
    return pushes[0] if pushes else None


def cmd_status(args: argparse.Namespace, repos: list[Repo]) -> int:
    state = load_state(args.state)
    for repo in repos:
        entry = state.get(repo.name)
        if entry is None:
            print(f"  {repo.slug}: not pushed")
            continue
        r = latest_run(entry)
        what = "no run yet" if r is None else f"{r['status']} {r.get('conclusion') or ''}".strip()
        print(f"  {repo.slug}: {what}" + (f"  {r['url']}" if r else ""))
    return 0


def upstream_ci(repo: Repo) -> str:
    out = gh(
        "api",
        f"repos/{repo.slug}/commits/{repo.sha}/check-runs?per_page=100",
        "-q",
        '[.check_runs[].conclusion] | group_by(.) | map("\\(.[0])=\\(length)") | join(" ")',
        check=False,
    )
    return out.strip() or "none"


def failed_log_tail(repo: str, job_id: int) -> str:
    # Some gh versions reject colored logs. Strip terminal controls before keeping any text.
    cmd = ["gh", "api", f"repos/{repo}/actions/jobs/{job_id}/logs"]
    result = run_cmd(cmd)
    if result["rc"] and "--allow-escape-sequences" in result["err"]:
        result = run_cmd([*cmd, "--allow-escape-sequences"])
    if result["rc"]:
        return f"Log unavailable (exit {result['rc']})"
    clean = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", result["out"])
    return "\n".join(
        "".join(c for c in line if c.isprintable() or c == "\t") for line in clean.splitlines()[-LOG_TAIL:]
    )


def cmd_collect(args: argparse.Namespace, repos: list[Repo]) -> int:
    state = load_state(args.state)
    out_dir = args.out or args.cache / "cloud" / "results" / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8])
    out_dir.mkdir(parents=True, exist_ok=True)
    save_state(out_dir / "manifest.json", {repo.name: state[repo.name] for repo in repos if repo.name in state})
    rows = []
    for repo in repos:
        entry = state.get(repo.name)
        row: dict[str, Any] = {"slug": repo.slug, "name": repo.name}
        if entry is None:
            rows.append(row)
            continue
        row.update(entry)
        r = latest_run(entry)
        if r is not None:
            row["run_status"], row["run_conclusion"], row["run_url"] = r["status"], r.get("conclusion"), r["url"]
            view = gh_json("run", "view", str(r["databaseId"]), "-R", entry["repo"], "--json", "jobs")
            jobs = (view or {}).get("jobs") or []
            row["jobs"] = jobs
            row["summary"] = summarize_jobs(jobs)
            for failed in row["summary"]["failed"]:
                failed["log_tail"] = failed_log_tail(entry["repo"], failed["id"])
        row["upstream"] = upstream_ci(repo)
        rows.append(row)
        (out_dir / f"{repo.name}.cloud.json").write_text(json.dumps(row, indent=1) + "\n", encoding="utf-8")
        print(f"  {repo.slug}: {row.get('run_conclusion') or row.get('run_status') or 'no run'}")
    text = scorecard(rows)
    (out_dir / "_cloud.md").write_text(text + "\n", encoding="utf-8")
    print(f"\n{text}\n\nResults in {out_dir}")
    return 0


def cmd_archive(args: argparse.Namespace, repos: list[Repo]) -> int:
    state = load_state(args.state)
    for repo in repos:
        entry = state.get(repo.name)
        if entry is None:
            continue
        r = run_cmd(["gh", "repo", "archive", entry["repo"], "--yes"])
        print(f"  {entry['repo']}: {'archived' if r['rc'] == 0 else r['err'].strip()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["push", "status", "collect", "archive"])
    parser.add_argument("--list", type=Path, default=DEFAULT_LIST, help="repositories to use (default: %(default)s)")
    parser.add_argument("--repos", type=Path, default=DEFAULT_REPOS, help="pinned commits (default: %(default)s)")
    parser.add_argument("--only", nargs="+", metavar="WORD", help="only repositories whose owner/repo contains a word")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE, help="clone cache (default: %(default)s)")
    parser.add_argument("--manifest", type=Path, help="status/collect: use commits recorded by one push")
    parser.add_argument("--out", type=Path, help="collect: results directory")
    parser.add_argument("--hx", default=None, help="hx executable (default: the one beside this Python, else PATH)")
    parser.add_argument("--timeout", type=float, default=300, help="seconds per hx command (default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true", help="push: stage the commits, don't touch GitHub")
    parser.add_argument("--yes", action="store_true", help="push: don't ask before creating repos and starting runs")
    args = parser.parse_args(argv)

    if args.hx is None:
        beside = Path(sys.executable).parent / "hx"
        args.hx = str(beside) if beside.exists() else shutil.which("hx")
    if args.command == "push" and not args.hx:
        parser.error("hx not found: install heurix into this Python (pip install -e .) or pass --hx")
    args.cache = args.cache.expanduser().resolve()
    args.state = args.cache / "cloud" / "state.json"
    if args.out is not None:
        args.out = args.out.expanduser().resolve()

    repos = read_cloud_list(args.list, read_repos(args.repos))
    if args.only:
        words = [w.lower() for w in args.only]
        repos = [r for r in repos if any(w in r.slug.lower() for w in words)]
    if not repos:
        print("No repositories selected.", file=sys.stderr)
        return 2
    if args.manifest is not None:
        if args.command not in {"status", "collect"}:
            parser.error("--manifest is only for status and collect")
        args.state = args.manifest.expanduser().resolve()
        entries = load_state(args.state)
        repos = [r for r in repos if r.name in entries]
        if not repos:
            parser.error("manifest is missing or contains no selected repositories")
        for repo in repos:
            entry = entries[repo.name]
            if (
                entry.get("slug") != repo.slug
                or entry.get("sha") != repo.sha
                or not re.fullmatch(r"[0-9a-f]{40}", entry.get("commit", ""))
            ):
                parser.error(f"manifest does not match the pinned revision for {repo.slug}")
    command = {"push": cmd_push, "status": cmd_status, "collect": cmd_collect, "archive": cmd_archive}[args.command]
    return command(args, repos)


if __name__ == "__main__":
    sys.exit(main())
