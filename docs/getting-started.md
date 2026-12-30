# Getting started

Heurix (`hx`) is a deterministic codebase scanner and automated YAML synthesizer. It inspects your repository's files, lockfiles, runtime pins, Dockerfiles, and dependencies in milliseconds—without network calls or LLM hallucinations—and synthesizes production-ready GitHub Actions workflows, Dependabot maintenance files, and Kubernetes manifests.

## Install

Install with `pipx` (recommended for isolated global CLI usage) or `pip`:

```bash
pipx install heurix
# or
pip install heurix
```

The default install uses plain text and line-based prompts. For styled tables, colorized diffs and progress indicators, use `pipx install "heurix[rich]"`. For styled output and arrow-key menus, use `pipx install "heurix[interactive]"`. If your repository has its own templates in `.heurix/templates/`, install `heurix[templates]`. The GitHub Action and Docker image already include it.

Or install via the standalone shell script:

```bash
curl -fsSL https://raw.githubusercontent.com/Naveen-Boddepalli/heurix/main/install.sh | bash
```

Or run directly via Docker without installing Python:

```bash
docker run --rm -v "$(pwd):/workspace" ghcr.io/naveen-boddepalli/heurix:latest generate --dry-run
```

Requires Python `>= 3.10` when installed from PyPI.

## First scan

Inspect what Heurix infers about your project before writing any files:

```bash
hx scan
```

This prints the strongly-typed `ProjectContext` Intermediate Representation (IR) as JSON, including detected languages, pinned versions, package managers, backing services, container configurations, cloud deployment targets, required secrets, and the human-readable `explain_log`.

## Synthesize configurations

Run a dry-run preview first to see the reasoning tree and generated files:

```bash
hx generate --dry-run
```

Preview a terminal diff against existing files:

```bash
hx generate --diff
```

Generate and merge configurations interactively (or pass `--yes` for non-interactive CI/automation):

```bash
hx generate
# or
hx generate --yes
```

## Policy overrides (`.heurix.toml`)

Heurix works with zero configuration by default. To enforce team-wide overrides (such as always running on `ubuntu-24.04-arm` or skipping Kubernetes generation), initialize a `.heurix.toml` file:

```bash
hx init
```

Example `.heurix.toml`:

```toml
[engine]
runner = "ubuntu-latest"
non_destructive = true

[ci]
include_dependabot = true
include_k8s = true

[overrides]
# python = "3.12"
# node = "24.x"
```

### CI workflow name

Heurix writes and checks `.github/workflows/ci.yml`. If your CI workflow already has another name, point Heurix at it instead of adding a second workflow:

```toml
[ci]
workflow = "tests.yaml"
```

`hx generate` merges into that file, and `hx check` reads it. Repositories that use Renovate get no `dependabot.yml`, and `hx check` doesn't ask for one.

### CI path filters

By default, a new workflow for a monorepo without a root package gets a `paths:` filter covering root files, `.github/workflows/**`, and each package; other repos run CI on every change. An existing `ci.yml` keeps its triggers as you wrote them. You can control this in `[ci]`:

```toml
[ci]
paths_ignore = ["docs/**", "**/*.md"]  # skip CI when only these files change
# paths = ["src/**", "tests/**"]       # run CI only when these files change
```

- `paths` replaces the inferred monorepo filter. Set `paths = []` to turn filtering off.
- `paths_ignore` is emitted as `paths-ignore`. GitHub does not allow `paths` and `paths-ignore` on the same event, so when a `paths` list also exists (yours or the monorepo one), the ignores are added to it as `!pattern` entries.
- Patterns must not start with `!`. Put exclusions in `paths_ignore`.
- When either key is set, `hx generate` overwrites the trigger filters in an existing `ci.yml` and lists the old values it replaced.

### Hardening existing workflows

New workflows are generated hardened: least-privilege `permissions`, a `concurrency` group, job timeouts, and `persist-credentials: false` on checkout. A workflow that already exists keeps the hardening it has, because adding `permissions: contents: read` can break a job that pushes, comments, or deploys with the job token. To add what's missing:

```toml
[ci]
harden = true
timeout_minutes = 30   # optional; default 60, GitHub's own default is 360
```

- `hx generate` lists every key it adds before writing.
- Only missing keys are added. A `permissions`, `concurrency`, `timeout-minutes`, or `persist-credentials` you already set is kept, so a checkout with `persist-credentials: true` keeps working.
- Jobs you wrote yourself are left alone. If one of them needs write access, give it its own `permissions:` block, which overrides the workflow-level one for that job.

### Pinning actions to commit SHAs

Tags such as `@v7` can be moved to different code. To pin every action to the commit its tag points at now, run:

```bash
hx pin --dry-run   # preview
hx pin
```

Each `uses: actions/checkout@v7` becomes `uses: actions/checkout@<sha>  # v7`, and Dependabot keeps the pins updated. If your repository uses a GitHub Actions lockfile (`.github/workflows/actions.lock`), use `gh actions-lock` instead. In that case `hx generate` keeps the locked refs, reuses them for new steps, and lists any new action that needs `gh actions-lock` before the workflow can run. `hx check` reports the same gap as an error.

## Preserving custom YAML edits

Whenever Heurix updates an existing `.github/workflows/ci.yml`, it uses `ruamel.yaml` round-trip AST merging rather than overwriting the file. It changes only jobs it generated: your own jobs (Slack notifications, deployment hooks, or a hand-written `test` job, next to which Heurix adds `heurix-test`) and any step marked with `# @heurix:preserve` are left untouched:

```yaml
      - name: Notify team on failure # @heurix:preserve
        if: failure()
        uses: slackapi/slack-github-action@v1
```

## Upgrading to 1.0

Start from a clean checkout. Keep your existing `.heurix.toml` and preview the proposed changes with `hx generate --dry-run --diff`. To accept them, run `hx generate`, review the Git diff and run `hx check`. Use `hx check --security` for a separate review of workflow security. Both `hx fix` and `hx fix --diff` write files. Review preserved steps and manually resolve findings outside the generator's control.

- **Bun projects** can keep their Node compatibility declarations. A Bun-only job needs no additional Node step. Explicit Node setup steps still need a compatible version.
- **Deployment credentials** for Vercel, Firebase and Netlify belong to deploy jobs. Use distinct test credentials if your tests previously depended on the same names.
- **Kubernetes** generation follows project intent. Set `include_k8s = true` under `[ci]` to include Kubernetes in both drift checks and repairs.
- **GitHub Action** users should pin the published release commit and review any explicit `version` override. An override selects the CLI from PyPI independently of the Action revision. Existing SHA pins stay on their original release.

### Compatibility during 1.x

Within 1.x, documented commands, flags, configuration keys and Action inputs and outputs retain their meanings. Deprecated interfaces will be documented in the changelog before removal in a major release. The same policy applies to existing fields and types in JSON scan and check reports. Consumers should accept new fields and findings. For `hx check`, exit 0 means no findings, 1 indicates findings or a failed check, and 2 indicates invalid usage. Parse JSON for details instead of matching console text.

Generated YAML, inferred defaults, diagnostics and private Python APIs can change as detectors improve. Review diffs when upgrading. To roll back, reinstall the previous package version, restore the prior Action pin and revert only the generated changes you reviewed.

### Supported scope and limits

The CLI requires Python 3.10 or newer. The repository test matrix covers 3.10 through 3.12. The composite Action supports Linux and macOS runners. See the [detection rules](heuristics.md) for supported project layouts and the [CLI reference](cli-reference.md) for commands. Scanning and generation work offline. Resolving remote refs with `hx pin` requires network access.

The built-in validator checks YAML structure and required fields. A target cluster or CI provider can impose additional rules. Generated jobs run the project's own checks, so existing formatting failures, missing credentials and package registry outages can still fail a run.
