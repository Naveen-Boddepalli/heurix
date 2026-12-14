# Non-Destructive Smart Merge (`ruamel.yaml`)

Infrastructure generators fail when regenerating files overwrites manual edits—such as custom deployment steps, Slack notifications, or modified triggers. Heurix solves this with AST round-trip merging via `ruamel.yaml`.

## How `SmartMerger` works

1. **AST Preservation:** Existing YAML files are parsed into `CommentedMap` and `CommentedSeq` AST structures that retain formatting, quotes, and inline comments. The merged file is written back with the file's own indentation (whether list dashes sit at their parent key's column or under it), its `---` start marker, and the comments and blank lines around jobs and steps. Every key whose value the merge leaves unchanged (your jobs, `on:`, a strategy inside Heurix's job) is then written back exactly as it was in the file, so a job with its own list indentation, a multi-line flow list, `run :` or a line of only spaces stays byte for byte the same; only what Heurix changes or adds takes the file's main layout. Re-running on the same input gives the same file.
2. **Only Heurix's jobs are updated.** An existing job counts as Heurix's when the file starts with Heurix's header comment (`# Synthesized deterministically by Heurix (hx)`), or when the job has Heurix's `Checkout repository` step and a step named after what it does (`Run tests (python)`, `Lint code (node)`, `Build (rust)`, `Deploy to Vercel (Production)`). Any other job is yours and is never changed, even one called `test`. When your job uses an ID Heurix generates, Heurix's job is added next to it as `heurix-<id>` (for example `heurix-test`), the generated jobs that need it point at the new ID, and `hx generate` says so. To use your job instead of Heurix's, put `# @heurix:preserve` on the line above its key and delete `heurix-<id>`. If you later remove your job, the next `hx generate` renames `heurix-<id>` back to `<id>`. Custom jobs with other IDs (`slack_notify`, `security_scan`) are kept, and existing jobs keep their order.
3. **Managed Job Step Merging:** Inside Heurix's jobs, Heurix updates generated steps (e.g., updating Python from `3.11` to `3.12` or adding `setup-uv`) while retaining user-authored steps tagged with `# @heurix:preserve`. On a generated step it keeps what you added that Heurix doesn't generate: `id`, `if`, `shell`, `continue-on-error`, `timeout-minutes`, `working-directory`, and `env` entries it doesn't set.
4. **Comment Directives:** Place `# @heurix:preserve` (or `# @autoyaml:preserve`) directly above or inline on any step to guarantee it survives every `hx generate` run:

```yaml
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Set up Python 3.12
        uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      # @heurix:preserve
      - name: Send Slack notification on failure
        if: failure()
        uses: slackapi/slack-github-action@v1
```

5. **Job-Level Keys:** Heurix owns `runs-on`, `services`, `needs`, and the matrix axes it generates in its jobs. In `strategy`, those are `os` and the language version axis (`python-version`, `node-version`, `go-version`, `toolchain`): Heurix updates them, or removes them when it no longer generates them. Your own axes, `include` / `exclude` and other strategy keys stay, and a value that uses one of the matrix's axes (`runs-on: ${{ matrix.platform }}`, `architecture: ${{ matrix.arch }}`) is never replaced by one that doesn't. To keep your own value for any key, put the directive at the end of that key's line:

```yaml
jobs:
  test:
    runs-on: ubuntu-24.04  # @heurix:preserve pinned by SRE
    strategy:  # @heurix:preserve
      matrix:
        python-version: ['3.11', '3.12']
```

6. **Replacement Notices:** When a merge would replace or remove a value in an existing workflow without a preserve directive (`runs-on`, `needs`, `services`, the working directory, a matrix axis, a generated step's `run:` command, action or `with:` value), `hx generate` lists each one before writing, so edits are never lost silently.
7. **Action Versions Never Move Backwards:** On a generated step, Heurix keeps your `uses:` ref when it is newer than its default (for example `astral-sh/setup-uv@v11` after a Dependabot bump) or when it isn't a version tag at all (a commit SHA, with its `# v1.2.3` comment, or a branch). It upgrades refs that are older than its default. Versions you set in `.heurix.toml` (`[ci].action_versions`, or `[ci].action_shas` with `pin_actions = true`) always win.
   In a workflow listed in `.github/workflows/actions.lock`, every existing ref is kept exactly, even an older one, unless `.heurix.toml` sets it, because a ref the lockfile doesn't list fails the run. New steps reuse a ref already locked for the same action, so only new actions need `gh actions-lock`.

8. **Triggers Are Yours:** An existing `on:` block is kept as you wrote it. Path filters change only when `.heurix.toml` sets `[ci].paths` or `paths_ignore`; then `paths` and `paths-ignore` replace each other rather than appearing on the same event, which GitHub rejects.
9. **One File per Workflow:** Heurix merges into an existing file whose name differs only in case or extension, such as `CI.yml` or `ci.yaml` for `ci.yml`, on every operating system.

What the merge can't keep: a file that mixes both list layouts is written with the more common one, flow lists spread over several lines (`[a, b]` written one item per line) are written on one line, and `key :` spacing becomes `key:`.

## Disabling Smart Merge

If you ever want a clean rewrite of synthesized targets in `.heurix.toml`, set `non_destructive = false` under `[engine]`:

```toml
[engine]
non_destructive = false
```
