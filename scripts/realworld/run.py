"""Run heurix against pinned public repositories and print a scorecard.

For every repository in repos.txt this clones the pinned commit (once, into a cache), then in two
copies of it runs the commands a new user would:

* read-only: ``hx scan``, ``hx check``, ``hx check --security -f json`` and ``-f sarif``, ``hx diff``
* merge copy: ``hx generate`` into the repository's own CI workflow, ``hx check``, ``hx generate``
  again (must change nothing), and actionlint (only errors the original file didn't have count)
* fresh copy: the CI workflow and dependabot.yml removed first, then the same, plus
  ``hx check --security``

It flags crashes, timeouts, invalid JSON/SARIF reports, failing ``generate``/``check``, output that
changes on a second ``generate``, merges that change or remove the repository's own jobs or
triggers, new workflow files beside an existing one, and actionlint errors in generated workflows.
Per-repository results go to ``<out>/<name>.json`` and the scorecard to ``<out>/_report.md``.

Exit status: 0 when no repository has a flagged problem, 1 otherwise, 2 for bad arguments.

    python scripts/realworld/run.py                     # every repository
    python scripts/realworld/run.py --only flask hono   # names containing these words
    python scripts/realworld/run.py --baseline DIR      # also compare with an earlier run's output

It reads only what heurix itself reads; the generated workflows are not run.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

HERE = Path(__file__).resolve().parent
DEFAULT_REPOS = HERE / "repos.txt"
DEFAULT_CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "heurix-realworld"
CI_NAMES = ("ci.yml", "ci.yaml")
DEPENDABOT_NAMES = ("dependabot.yml", "dependabot.yaml")


@dataclass(frozen=True)
class Repo:
    slug: str  # owner/repo
    sha: str

    @property
    def name(self) -> str:
        return self.slug.replace("/", "_")


def read_repos(path: Path) -> list[Repo]:
    repos = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 2 or parts[0].count("/") != 1 or len(parts[1]) != 40:
            raise SystemExit(f"{path}:{lineno}: expected 'owner/repo <40-character commit>', got {raw!r}")
        repos.append(Repo(parts[0], parts[1]))
    return repos


# ---------------------------------------------------------------------------------------------
# Running commands


def run(cmd: list[str], cwd: Path | None = None, timeout: float = 300) -> dict[str, Any]:
    """Run a command and keep what the report needs; never raises for a failing command."""
    env = {**os.environ, "NO_COLOR": "1", "COLUMNS": "200", "TERM": "dumb", "GIT_TERMINAL_PROMPT": "0"}
    start = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
        rc: int | str = proc.returncode
        out, err = proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        rc = "TIMEOUT"
        out = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
    return {
        "cmd": " ".join(cmd),
        "rc": rc,
        "secs": round(time.monotonic() - start, 2),
        "out": out,
        "err": err,
    }


def ensure_clone(repo: Repo, cache: Path) -> Path:
    """Shallow-fetch the pinned commit into the cache, reusing it when it is already there."""
    dest = cache / "repos" / repo.name
    stamp = dest / ".git" / "heurix-realworld-sha"
    if stamp.exists() and stamp.read_text().strip() == repo.sha:
        return dest
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    git = ["git", "-c", "advice.detachedHead=false", "-c", "core.hooksPath=/dev/null", "-C", str(dest)]
    for step in (
        ["init", "-q"],
        ["remote", "add", "origin", f"https://github.com/{repo.slug}.git"],
        ["fetch", "-q", "--depth", "1", "origin", repo.sha],
        ["checkout", "-q", "--detach", "FETCH_HEAD"],
    ):
        result = run(git + step, timeout=600)
        if result["rc"] != 0:
            shutil.rmtree(dest, ignore_errors=True)
            raise RuntimeError(f"git {' '.join(step)} failed for {repo.slug}: {result['err'].strip()}")
    stamp.write_text(repo.sha + "\n")
    return dest


def snapshot(root: Path) -> dict[str, str]:
    """Content hash of every file outside .git, keyed by relative path."""
    hashes = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for fn in filenames:
            p = Path(dirpath, fn)
            if p.is_symlink() or not p.is_file():
                continue
            hashes[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashes


def changed_files(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))


def find_named(directory: Path, names: tuple[str, ...]) -> Path | None:
    if not directory.is_dir():
        return None
    return next((p for p in sorted(directory.iterdir()) if p.name.lower() in names), None)


def actionlint_errors(path: Path | None, actionlint: str | None) -> list[str] | None:
    """actionlint messages for a workflow file (no line numbers, so they compare across edits)."""
    if path is None or not path.exists() or actionlint is None:
        return None
    proc = subprocess.run(
        [actionlint, "-no-color", "-format", "{{range $e := .}}{{$e.Kind}}|{{$e.Message}}\n{{end}}", str(path)],
        capture_output=True,
        text=True,
    )
    # The type listed after "in object type" depends on whether actionlint can find the repository's
    # reusable workflows, which it can't for the copy of the original file.
    lines = (re.sub(r" in object type \{.*", "", line) for line in proc.stdout.splitlines())
    return sorted({line for line in lines if line.strip()})


# ---------------------------------------------------------------------------------------------
# Merge analysis


def load_yaml(text: str) -> dict[Any, Any]:
    try:
        data = YAML(typ="safe").load(text)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def merge_damage(original: str, merged: str) -> list[str]:
    """What a merge changed in the repository's own workflow: jobs, triggers and removed lines."""
    a, b = load_yaml(original), load_yaml(merged)
    issues = []
    jobs_a: dict[str, Any] = a["jobs"] if isinstance(a.get("jobs"), dict) else {}
    jobs_b: dict[str, Any] = b["jobs"] if isinstance(b.get("jobs"), dict) else {}
    for job_id, job in jobs_a.items():
        if job_id not in jobs_b:
            issues.append(f"job {job_id!r} removed")
        elif jobs_b[job_id] != job:
            issues.append(f"job {job_id!r} changed")
    # YAML 1.1 reads a bare `on:` key as True.
    if a.get("on", a.get(True)) != b.get("on", b.get(True)):
        issues.append("triggers (on:) changed")
    removed = [line[2:] for line in difflib.ndiff(original.splitlines(), merged.splitlines()) if line.startswith("- ")]
    if removed:
        issues.append(f"{len(removed)} original line(s) removed or changed, first: {removed[0].strip()[:120]!r}")
    return issues


# ---------------------------------------------------------------------------------------------
# One repository


def has_traceback(step: dict[str, Any]) -> bool:
    return "Traceback (most recent call last)" in step.get("out", "") + step.get("err", "")


def json_ok(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def check_repo(repo: Repo, args: argparse.Namespace) -> dict[str, Any]:
    hx, actionlint, timeout = args.hx, args.actionlint, args.timeout
    result: dict[str, Any] = {"name": repo.name, "slug": repo.slug, "sha": repo.sha}
    try:
        clone = ensure_clone(repo, args.cache)
    except RuntimeError as exc:
        result["harness_error"] = str(exc)
        return result

    work = args.out / "work" / repo.name
    if work.exists():
        shutil.rmtree(work)
    merge_dir, fresh_dir = work / "merge", work / "fresh"
    for d in (merge_dir, fresh_dir):
        shutil.copytree(clone, d, symlinks=True)

    steps: dict[str, dict[str, Any]] = {}
    result["steps"] = steps

    def hx_step(key: str, *argv: str, cwd: Path, track: bool = False) -> None:
        before = snapshot(cwd) if track else None
        steps[key] = run([hx, *argv, "-p", str(cwd)], timeout=timeout)
        if before is not None:
            steps[key]["changed"] = changed_files(before, snapshot(cwd))

    # Read-only commands, on the untouched merge copy.
    hx_step("scan", "scan", cwd=merge_dir)
    hx_step("check", "check", cwd=merge_dir)
    hx_step("check_sec_json", "check", "--security", "-f", "json", cwd=merge_dir)
    hx_step("check_sarif", "check", "--security", "-f", "sarif", cwd=merge_dir)
    hx_step("diff", "diff", cwd=merge_dir)
    steps["check_sec_json"]["json_ok"] = json_ok(steps["check_sec_json"]["out"])
    steps["check_sarif"]["json_ok"] = json_ok(steps["check_sarif"]["out"])

    workflows = merge_dir / ".github" / "workflows"
    original_ci = find_named(workflows, CI_NAMES)
    original_text = original_ci.read_text(encoding="utf-8", errors="replace") if original_ci else None
    original_files = sorted(p.name for p in workflows.iterdir()) if workflows.is_dir() else []

    # Merge into the repository's own CI workflow (or create it, when there is none).
    hx_step("gen_merge", "generate", "-y", "--non-interactive", cwd=merge_dir, track=True)
    hx_step("check_after_merge", "check", cwd=merge_dir)
    hx_step("gen_merge2", "generate", "-y", "--non-interactive", cwd=merge_dir, track=True)
    merged_ci = find_named(workflows, CI_NAMES)
    merge: dict[str, Any] = {"workflow": merged_ci.name if merged_ci else None, "had_ci": original_ci is not None}
    merged_errors = actionlint_errors(merged_ci, actionlint)
    if original_text is not None and merged_ci is not None:
        merge["damage"] = merge_damage(original_text, merged_ci.read_text(encoding="utf-8", errors="replace"))
        orig_copy = work / f"original-{original_ci.name}"  # type: ignore[union-attr]
        orig_copy.write_text(original_text, encoding="utf-8")
        before_errors = actionlint_errors(orig_copy, actionlint) or []
        merge["new_files"] = sorted({p.name for p in workflows.iterdir()} - set(original_files))
        merge["actionlint_new"] = sorted(set(merged_errors) - set(before_errors)) if merged_errors is not None else None
    else:
        merge["damage"], merge["new_files"] = [], []
        merge["actionlint_new"] = merged_errors
    result["merge"] = merge

    # Fresh: without the CI workflow and dependabot.yml.
    for victim in (
        find_named(fresh_dir / ".github" / "workflows", CI_NAMES),
        find_named(fresh_dir / ".github", DEPENDABOT_NAMES),
    ):
        if victim is not None:
            victim.unlink()
    hx_step("gen_fresh", "generate", "-y", "--non-interactive", cwd=fresh_dir, track=True)
    hx_step("check_after_fresh", "check", cwd=fresh_dir)
    hx_step("check_sec_after_fresh", "check", "--security", "-f", "json", cwd=fresh_dir)
    hx_step("gen_fresh2", "generate", "-y", "--non-interactive", cwd=fresh_dir, track=True)
    fresh_ci = find_named(fresh_dir / ".github" / "workflows", CI_NAMES)
    result["fresh"] = {
        "workflow": fresh_ci.name if fresh_ci else None,
        "jobs": len(load_yaml(fresh_ci.read_text(encoding="utf-8")).get("jobs") or {}) if fresh_ci else 0,
        "lines": len(fresh_ci.read_text(encoding="utf-8").splitlines()) if fresh_ci else 0,
        "actionlint": actionlint_errors(fresh_ci, actionlint),
    }

    result["issues"] = find_issues(result)
    for step in steps.values():  # keep the results small; the checks above saw the whole output
        step["out"], step["err"] = step["out"][-20000:], step["err"][-20000:]
    if not args.keep_work:
        shutil.rmtree(work, ignore_errors=True)
    return result


def find_issues(result: dict[str, Any]) -> list[str]:
    steps = result["steps"]
    issues = []
    crashed = [k for k, v in steps.items() if v["rc"] == "TIMEOUT" or has_traceback(v)]
    if crashed:
        issues.append(f"crash or timeout in {', '.join(crashed)}")
    for key in ("gen_merge", "check_after_merge", "gen_merge2", "gen_fresh", "check_after_fresh", "gen_fresh2"):
        if key not in crashed and steps[key]["rc"] != 0:
            issues.append(f"{key} exited {steps[key]['rc']}")
    for key in ("check_sec_json", "check_sarif"):
        if not steps[key]["json_ok"]:
            issues.append(f"{key} output is not valid JSON")
    for key in ("gen_merge2", "gen_fresh2"):
        if steps[key].get("changed"):
            issues.append(f"{key} not idempotent, changed {steps[key]['changed']}")
    merge = result["merge"]
    issues += [f"merge: {d}" for d in merge["damage"]]
    if merge["new_files"]:
        issues.append(f"merge: new workflow file(s) beside the existing one: {merge['new_files']}")
    if merge["actionlint_new"]:
        issues.append(f"merge: new actionlint errors: {merge['actionlint_new'][:3]}")
    if result["fresh"]["actionlint"]:
        issues.append(f"fresh: actionlint errors: {result['fresh']['actionlint'][:3]}")
    return issues


# ---------------------------------------------------------------------------------------------
# Report


def rc_mark(step: dict[str, Any] | None) -> str:
    if step is None:
        return "-"
    return "ok" if step["rc"] == 0 else str(step["rc"])


def report(results: list[dict[str, Any]], baseline: Path | None) -> str:
    lines = [
        "| Repo | scan | check | generate (merge / fresh) | check after | idempotent | merge safe | actionlint | jobs | "
        "slowest |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        if "harness_error" in r:
            lines.append(f"| {r['slug']} | harness error: {r['harness_error'][:80]} |" + " |" * 8)
            continue
        s = r["steps"]
        idem = "yes" if not (s["gen_merge2"].get("changed") or s["gen_fresh2"].get("changed")) else "**no**"
        merge = r["merge"]
        if not merge["had_ci"]:
            safe = "no ci.yml"
        else:
            safe = "yes" if not (merge["damage"] or merge["new_files"]) else "**no**"
        lint_new, lint_fresh = merge["actionlint_new"], r["fresh"]["actionlint"]
        lint = "n/a" if lint_fresh is None else f"{len(lint_new or [])} / {len(lint_fresh)}"
        slow_key, slow = max(((k, v["secs"]) for k, v in s.items()), key=lambda kv: kv[1])
        lines.append(
            f"| {r['slug']} | {rc_mark(s['scan'])} | {rc_mark(s['check'])} | "
            f"{rc_mark(s['gen_merge'])} / {rc_mark(s['gen_fresh'])} | "
            f"{rc_mark(s['check_after_merge'])} / {rc_mark(s['check_after_fresh'])} | {idem} | {safe} | {lint} | "
            f"{r['fresh']['jobs']} | {slow:.1f}s {slow_key} |"
        )
    flagged = [r for r in results if r.get("issues") or "harness_error" in r]
    lines += ["", f"{len(results) - len(flagged)}/{len(results)} repositories with nothing flagged.", ""]
    for r in flagged:
        lines.append(f"- **{r['slug']}**")
        for issue in r.get("issues") or [r.get("harness_error", "")]:
            lines.append(f"  - {issue[:400]}")
    if baseline is not None:
        lines += ["", f"## Compared with {baseline}", ""]
        lines += compare(results, baseline) or ["No differences in exit codes, issues or actionlint errors."]
    lines.append("")
    lines.append("actionlint column: new errors in the merged workflow / errors in the fresh workflow.")
    return "\n".join(lines)


def compare(results: list[dict[str, Any]], baseline: Path) -> list[str]:
    out = []
    for r in results:
        path = baseline / f"{r['name']}.json"
        if "harness_error" in r or not path.exists():
            continue
        b = json.loads(path.read_text(encoding="utf-8"))
        if "steps" not in b:
            continue
        diffs = []
        for key, step in r["steps"].items():
            old = b["steps"].get(key)
            if old is not None and old["rc"] != step["rc"]:
                diffs.append(f"{key} exit {old['rc']} -> {step['rc']}")
        fixed = sorted(set(b.get("issues", [])) - set(r["issues"]))
        new = sorted(set(r["issues"]) - set(b.get("issues", [])))
        diffs += [f"fixed: {i[:200]}" for i in fixed] + [f"new: {i[:200]}" for i in new]
        old_jobs, new_jobs = b.get("fresh", {}).get("jobs"), r["fresh"]["jobs"]
        if old_jobs is not None and old_jobs != new_jobs:
            diffs.append(f"fresh jobs {old_jobs} -> {new_jobs}")
        if diffs:
            out.append(f"- **{r['slug']}**")
            out += [f"  - {d}" for d in diffs]
    return out


# ---------------------------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repos", type=Path, default=DEFAULT_REPOS, help="repository list (default: %(default)s)")
    parser.add_argument("--only", nargs="+", metavar="WORD", help="only repositories whose owner/repo contains a word")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE, help="clone cache (default: %(default)s)")
    parser.add_argument("--out", type=Path, help="results directory (default: <cache>/results/<timestamp>)")
    parser.add_argument("--baseline", type=Path, help="results directory of an earlier run to compare with")
    parser.add_argument("--hx", default=None, help="hx executable (default: the one beside this Python, else PATH)")
    parser.add_argument("--jobs", type=int, default=4, help="repositories checked at once (default: %(default)s)")
    parser.add_argument("--timeout", type=float, default=300, help="seconds per command (default: %(default)s)")
    parser.add_argument("--keep-work", action="store_true", help="keep the merge and fresh copies in <out>/work")
    args = parser.parse_args(argv)

    if args.hx is None:
        beside = Path(sys.executable).parent / "hx"
        args.hx = str(beside) if beside.exists() else shutil.which("hx")
    if not args.hx:
        parser.error("hx not found: install heurix into this Python (pip install -e .) or pass --hx")
    args.actionlint = shutil.which("actionlint")
    args.cache = args.cache.expanduser().resolve()
    if args.out is None:
        args.out = args.cache / "results" / time.strftime("%Y%m%d-%H%M%S")
    args.out = args.out.expanduser().resolve()
    if args.baseline is not None and not args.baseline.is_dir():
        parser.error(f"--baseline {args.baseline} is not a directory")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repos = read_repos(args.repos)
    if args.only:
        words = [w.lower() for w in args.only]
        repos = [r for r in repos if any(w in r.slug.lower() for w in words)]
    if not repos:
        print("No repositories selected.", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("GIT_LFS_SKIP_SMUDGE", "1")  # clones need no LFS content
    version = run([args.hx, "--version"])["out"].strip()
    print(f"{version or args.hx}: {len(repos)} repositories, results in {args.out}", flush=True)
    if args.actionlint is None:
        print("actionlint not on PATH: workflows won't be linted.", file=sys.stderr)

    results: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = {pool.submit(check_repo, repo, args): repo for repo in repos}
        for future in concurrent.futures.as_completed(futures):
            repo = futures[future]
            try:
                r = future.result()
            except Exception as exc:  # a harness bug shouldn't lose the other repositories
                r = {"name": repo.name, "slug": repo.slug, "sha": repo.sha, "harness_error": repr(exc)}
            results[repo.name] = r
            (args.out / f"{repo.name}.json").write_text(json.dumps(r, indent=1) + "\n", encoding="utf-8")
            state = "harness error" if "harness_error" in r else f"{len(r['issues'])} issue(s)"
            print(f"  {repo.slug}: {state}", flush=True)

    ordered = [results[r.name] for r in repos]
    text = report(ordered, args.baseline)
    (args.out / "_report.md").write_text(text, encoding="utf-8")
    print()
    print(text)
    return 1 if any(r.get("issues") or "harness_error" in r for r in ordered) else 0


if __name__ == "__main__":
    sys.exit(main())
