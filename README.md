# Heurix (`hx`)

[![CI](https://github.com/Naveen-Boddepalli/heurix/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Naveen-Boddepalli/heurix/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/heurix)](https://pypi.org/project/heurix/)
[![Python versions](https://img.shields.io/pypi/pyversions/heurix)](https://pypi.org/project/heurix/)
[![License: MIT](https://img.shields.io/pypi/l/heurix)](LICENSE)

> **Deterministic Codebase Scanner & Automated YAML Synthesizer**  
> *100% Deterministic • Offline-Capable • Deep Heuristic Analysis • Non-Destructive AST Smart Merge*

<!-- TODO(demo-gif): add a short screen recording of `hx generate` and `hx check --security` here, e.g.
     ![hx generate and hx check --security in a sample repo](docs/assets/demo.gif) -->

---

## Use It as a GitHub Action

Fail a pull request when its workflows drift from the repository or have security issues. GitHub's Ubuntu and macOS runners already have the Python 3.10+ the action needs; Windows runners aren't supported.

```yaml
name: Heurix
on: [push, pull_request]
permissions:
  contents: read
jobs:
  heurix:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          persist-credentials: false
      - uses: Naveen-Boddepalli/heurix@acba63012215c9a88156bd12bfd6dbb70520f64e  # v1.0.0
```

The examples pin v1.0.0 by its commit SHA, as `hx check --security` recommends for third-party actions. Dependabot keeps the SHA and its `# v1.0.0` comment up to date. You can also use `@v1.0.0` for this release or `@v1` to follow every 1.x release.

To show findings in the **Security → Code scanning** tab, write a SARIF report and upload it before failing the job:

```yaml
    permissions:
      contents: read
      security-events: write
    steps:
      - uses: actions/checkout@v7
        with:
          persist-credentials: false
      - id: heurix
        uses: Naveen-Boddepalli/heurix@acba63012215c9a88156bd12bfd6dbb70520f64e  # v1.0.0
        with:
          format: sarif
          output-file: heurix.sarif
          fail-on-findings: false
      - uses: github/codeql-action/upload-sarif@v4
        with:
          sarif_file: heurix.sarif
      - if: steps.heurix.outputs.exit-code != '0'
        run: exit 1
```

### Comments and fix pull requests

The action can also work like a bot, on your own Actions minutes (free for public repositories). `comment: true` posts the report on pull requests and keeps that one comment up to date. `fix-pr: true`, run on pushes to your default branch or on a schedule, opens a pull request with the changes `hx fix` writes when the workflows drift, updates it while the drift changes, and closes it once the drift is gone:

```yaml
      - uses: Naveen-Boddepalli/heurix@v1  # pin a release's commit SHA, as above
        with:
          fix-pr: true
          fail-on-findings: false
          token: ${{ secrets.HEURIX_TOKEN }}  # needs the Workflows permission
```

GitHub doesn't let the built-in `GITHUB_TOKEN` change files in `.github/workflows/`, so fix pull requests need a fine-grained personal access token or a GitHub App token. [docs/drift-detection.md](docs/drift-detection.md#open-pull-requests-that-fix-drift) has the full workflows and the permissions to grant.

All inputs (`path`, `security`, `format`, `output-file`, `fail-on-findings`, `version`, `comment`, `fix-pr`, `fix-branch`, `token`) are described in [docs/drift-detection.md](docs/drift-detection.md#github-action).

---

## Overview

**Heurix** (CLI alias: `hx`) is an offline-capable, pure-logic codebase scanner and infrastructure YAML synthesizer. It inspects `.gitignore`-filtered repository files once via `RepoIndexer` into a strongly-typed `ProjectContext` Intermediate Representation (IR), cross-references lockfiles, manifests, Dockerfiles, compose configurations, `.env` templates, and cloud deployment targets, and deterministically synthesizes schema-validated CI/CD workflows, Dependabot maintenance files, and Kubernetes manifests.

### Why Pure Logic?
- **100% Deterministic & Reproducible:** No LLM hallucinations or non-determinism; vetted action pins with least-privilege `permissions: contents: read` and customizable action versions/commit SHAs via `.heurix.toml`.
- **Instantaneous & Offline:** Runs locally in milliseconds without network calls or API keys. The one exception is `hx pin`, which you run explicitly to resolve action tags to commit SHAs.
- **Non-Destructive AST Smart Merge:** Traverses `ruamel.yaml` ASTs recursively to preserve comments, custom user jobs, triggers, and any step tagged with `# @heurix:preserve` or `# @autoyaml:preserve` across repeated runs.
- **Pre-Flight Schema Validation:** Validates single- and multi-document YAML outputs against JSON schemas (`PreflightValidator`) before writing a single byte to disk, with symlink/path-traversal protection.
- **Structural Drift Detection:** `hx check` parses existing CI workflows and Dependabot configs structurally to detect missing backing services, pinned runtime mismatches, or outdated package manager setup.

### Documentation & Interactive Playground
- **Web Docs & Live Playground:** `https://naveen-boddepalli.github.io/heurix/`
- **LLM Context Index:** `llms.txt` (and `https://naveen-boddepalli.github.io/heurix/llms-full.txt`)
- **Guides & Reference Docs (`docs/`):**
  - `docs/getting-started.md` — installation, first scan, and `.heurix.toml` overrides
  - `docs/heuristics.md` — full matrix for all 8 ecosystem detectors
  - `docs/cli-reference.md` — commands, flags, interactive prompts, and exit codes
  - `docs/smart-merge.md` — `ruamel.yaml` AST merging and `# @heurix:preserve`
  - `docs/kubernetes-and-ci.md` — synthesized GitHub Actions, Dependabot, and `k8s/` outputs
  - `docs/drift-detection.md` — running `hx check` in CI and pre-commit hooks
  - `docs/architecture.md` — unidirectional 5-layer IR architecture

### How Heurix Compares
| Tool | What it does | How Heurix relates |
|------|--------------|--------------------|
| GitHub starter workflows | Language templates offered in the Actions tab, which you edit by hand | `hx generate` fills in runtime versions, the package manager, backing services and env vars from the repo, and re-running it merges into your edited file instead of replacing it |
| [zizmor](https://github.com/zizmorcore/zizmor) | Security audit of GitHub Actions workflows | `hx check --security` runs 7 checks named after the equivalent zizmor audits and honours `# zizmor: ignore[...]`; use zizmor for a broader audit |
| [actionlint](https://github.com/rhysd/actionlint) | Syntax, expression and shell checks for workflow files | Heurix validates generated YAML against a schema but doesn't lint workflow syntax; run both |
| [pinact](https://github.com/suzuki-shunsuke/pinact), [ratchet](https://github.com/sethvargo/ratchet) | Pin action refs to commit SHAs | `hx pin` does the same for `.github/workflows/*.yml`, resolving tags with `git ls-remote` |

Heurix also checks a workflow against the repo it lives in (`hx check` reports missing services, outdated runtime versions and package-manager mismatches), and generates Dependabot config and Kubernetes manifests from the same scan.

---

## Installation & Deployment

### 1. Install via PyPI
```bash
pip install heurix
# or with pipx for isolated global CLI access (recommended)
pipx install heurix
```

The default install uses plain text and line-based prompts. For styled tables, colorized diffs and progress indicators, use `pipx install "heurix[rich]"`. For styled output and arrow-key menus, use `pipx install "heurix[interactive]"`. If your repository has its own templates in `.heurix/templates/`, install `heurix[templates]`. The GitHub Action and Docker image already include it.

### 2. Standalone One-Line Installer
```bash
curl -fsSL https://raw.githubusercontent.com/Naveen-Boddepalli/heurix/main/install.sh | bash
```

### 3. Docker Container (No Python installation required)
```bash
docker run --rm -v $(pwd):/workspace ghcr.io/naveen-boddepalli/heurix:latest generate
```

### 4. Local Development & Global Shell Alias
Clone the repository and install in editable mode:
```bash
git clone https://github.com/Naveen-Boddepalli/heurix.git
cd heurix
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev,build]'
```

To run `hx` from anywhere in your shell, add this to your `~/.zshrc` or `~/.bashrc`:
```bash
alias hx="/path/to/heurix/.venv/bin/hx"
```
Or execute directly from the repository root using `./hx`.

---

## Deployment & CI/CD Pipelines

The repository includes automated build, test, and publishing workflows:
- **Continuous Integration (`.github/workflows/ci.yml`):** On pull requests and pushes to `main`, lints with ruff and runs the test suite with branch coverage (85% floor) on Python 3.10–3.12, plus a job that checks `ruff format` and `mypy`.
- **PyPI Trusted Publishing (`.github/workflows/publish-pypi.yml`):** Builds sdist and wheel distributions and publishes to PyPI via GitHub Actions OIDC trusted publishing on release or `v*.*.*` tag push (plus manual `workflow_dispatch` for TestPyPI/PyPI).
- **Multi-Platform Docker Publishing (`.github/workflows/docker-publish.yml`):** Builds multi-arch (`linux/amd64`, `linux/arm64`) container images and publishes to `ghcr.io/naveen-boddepalli/heurix:latest`.
- **GitHub Pages Docs & Playground (`.github/workflows/pages.yml`):** Syncs `docs/` and `llms.txt`, builds the React + Vite frontend (`site/`), and deploys to GitHub Pages on push to `main`.
- **Production `Dockerfile` & `.dockerignore`:** Multi-stage minimal container runtime with a non-root user and `/workspace` mount point.
- **Homebrew Formula (`packaging/homebrew/heurix.rb`):** Tap-ready formula for `brew install`.
- **`Makefile`:** Developer tasks (`make test`, `make check`, `make build`, `make docker-build`, `make docker-run`, `make site-dev`, `make site-build`, `make clean`).

---

## CLI Commands & Usage

Both `hx` and `heurix` invoke the CLI. Running `hx` with no subcommand runs `hx generate`.

### 1. `hx generate` (or `hx`)
Scans the codebase, runs heuristic detectors, validates synthesized YAML, and writes or non-destructively merges outputs.

```bash
# Scan and generate with step-by-step explainability log
hx generate

# Preview synthesized files without modifying disk (Dry Run)
hx generate --dry-run

# Show a terminal diff of proposed changes
hx generate --diff

# Non-interactive mode (auto-apply changes without prompts)
hx generate --yes

# Skip Kubernetes manifest synthesis
hx generate --no-k8s

# Target a specific repository path
hx generate --path /path/to/project
```

When an existing file would change in interactive mode, Heurix lets you choose between applying the AST smart merge, previewing the diff (and re-prompting), creating a `.bak` backup before overwriting, or skipping the file.

### 2. `hx diff`
Compare existing repository configs against synthesized & smart-merged outputs without writing changes:
```bash
hx diff
```

### 3. `hx check` (Continuous Drift Detection & Security Audit)
Verifies structurally whether `.github/workflows/ci.yml` and `.github/dependabot.yml` match current codebase dependencies, pinned versions, backing services, and package managers. Exits with code `0` if synchronized, or `1` if drift is detected (ideal for CI and Git pre-commit hooks):
```bash
hx check
```

Add `--security` to audit every workflow for excessive token permissions, unpinned third-party actions, `pull_request_target`, template injection and persisted checkout credentials (rule IDs match zizmor). `--format json` or `--format sarif` prints a machine-readable report; SARIF uploads to GitHub code scanning:
```bash
hx check --security
hx check --security --format sarif > heurix.sarif
```

`hx fix` writes the changes `hx check` reports as drift, without prompts:
```bash
hx fix
```

In GitHub Actions you can also use Heurix as an action; see [docs/drift-detection.md](docs/drift-detection.md#github-action) for its inputs:
```yaml
- uses: Naveen-Boddepalli/heurix@acba63012215c9a88156bd12bfd6dbb70520f64e  # v1.0.0
  with:
    security: true
```

### 4. `hx pin`
Pin every workflow action to a full commit SHA, keeping the tag as a comment that Dependabot uses to update it (`uses: actions/checkout@<sha>  # v7`). Refs are resolved with `git ls-remote`, so no token is needed. In repositories that use a GitHub Actions lockfile (`.github/workflows/actions.lock`), use `gh actions-lock` instead; `hx generate` keeps locked refs and `hx check` reports actions missing from the lockfile.
```bash
hx pin --dry-run
hx pin
```

### 5. `hx scan`
Inspect the strongly-typed `ProjectContext` Intermediate Representation (IR) as JSON:
```bash
hx scan
```

### 6. `hx init` & `.heurix.toml` Policy Overrides
Initialize an optional `.heurix.toml` policy file for custom runners, synthesizer toggles, action SHA pinning, or version overrides:
```bash
hx init
```

Supported `.heurix.toml` sections:
- `[engine]`: `runner` (e.g., `"ubuntu-latest"`), `non_destructive` (`true` / `false`)
- `[ci]`: `include_dependabot`, `include_k8s`, `include_deploy`, `default_branch` (when set, the only trigger branch; unset, `main` and `master`), `pin_actions` (applies `action_shas`; run `hx pin` to pin every action), `action_shas` (40-char commit SHA mapping), `paths` / `paths_ignore` (trigger path filters for `push` and `pull_request`), `workflow` (the CI workflow's file name in `.github/workflows` when it isn't `ci.yml`, e.g. `"tests.yaml"`)
- `[overrides]`: explicit language runtime pins (`python = "3.12"`, `node = "24.x"`, etc.)

---

## Deep Heuristic Capabilities

1. **Weighted Polyglot Ecosystem Detection:** Scores root manifests and source file counts across Python, Node.js/TypeScript, Rust, Go, and C/C++ so primary language selection is deterministic and resilient to polyglot repos.
2. **Exact Version Pinning:** Discovers runtime pins from `.python-version`, `.tool-versions`, `pyproject.toml`, `.nvmrc` (preserving exact semver pins), `.node-version`, `package.json`, `netlify.toml`, `rust-toolchain.toml`, `go.mod`, and `CMakeLists.txt` (`CMAKE_CXX_STANDARD`).
3. **Lockfile & Virtualenv-Aware Commands:** Selects install, lint, build, and test commands plus caching for `uv` (`uv run ...`), `poetry` (`poetry run ...`), `pipenv`, `pip`, `pnpm`, `yarn`, `bun`, `npm`, `cargo`, `go`, `cmake`, `conan`, `vcpkg`, and `make` (guarding `Makefile` detection so non-C/C++ repos are never misclassified, running `run-clang-tidy` after CMake builds only when `.clang-tidy` exists, and adding a `golangci-lint` step only when the repo has a golangci-lint v2 config).
4. **Automatic Backing Service Provisioning:** Infers `postgres`, `redis`, and `mongodb` from dependency manifests (Python: `psycopg2`, `asyncpg`, `pymongo`, `motor`, `mongoengine`, `beanie`; Node.js: `prisma`, `ioredis`, `mongoose`, `mongodb`) and external `docker-compose.yml` services, aligning test credentials and configuring health checks and ports.
5. **Environment & Secret Isolation:** Parses `.env.example` / `.env.template` / `.env.sample` / `.env.dist` / `.env.local.example`, separating non-sensitive defaults (`env:` and `k8s/configmap.yaml`) from sensitive keys (`test_secrets` wired to `${{ secrets.KEY }}`, `deployment_secrets` isolated to deploy jobs), and enforcing top-level `permissions: contents: read`.
6. **Cloud Deployment Target Detection (`CloudDetector`):** Detects **Vercel** (`vercel.json`, `.vercel`, serverless `api/` routes), **Firebase** (`firebase.json`, `.firebaserc` project ID and features) and **Netlify** (`netlify.toml`), wiring required secrets and generating conditional `deploy_vercel` / `deploy_firebase` / `deploy_netlify` jobs (`[ci] include_deploy = false` turns them off).
7. **Monorepo Topology:** Detects `pnpm-workspace.yaml`, `turbo.json`, `nx.json`, `package.json` `workspaces`, Cargo `[workspace]` and `[tool.uv.workspace]`. A Cargo workspace and a Node workspace of more than 15 packages get one root job (`cargo test --workspace`, `pnpm -r --if-present run test`); smaller Node workspaces get a job per package, leaving out test fixtures and packages with nothing to run.
8. **Hardened Kubernetes & Kind Manifests (`k8s/`):** Generates production-hardened manifests with pod and container `securityContext` (`runAsNonRoot: true` with the image's UID when its Dockerfile runs as a non-root user, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true` with an `emptyDir` for `/tmp`, `drop: [ALL]` capabilities), generated when `.heurix.toml` asks for them (a `[kubernetes]` section or `[ci] include_k8s = true`) and skipped when the repository already has its own manifests or builds several images, `k8s/deployment.yaml`, `k8s/service.yaml`, `k8s/ingress.yaml` (`ingressClassName: nginx`), `k8s/configmap.yaml`, `k8s/secret.yaml`, and `k8s/kind-config.yaml`.
9. **Maintenance & Safety Controls:** Synthesizes `.github/dependabot.yml` covering `github-actions` and every detected ecosystem, with empty directory guards that prevent generating hollow workflows on repos with no code.

---

## Project Structure

```text
heurix/
├── pyproject.toml                  # Build & dependency metadata (scripts: hx, heurix)
├── Makefile                        # Dev, test, Docker, build, and docs site tasks
├── Dockerfile                      # Multi-stage production container image
├── heurix.md                       # Master architecture & product plan
├── llms.txt                        # LLM-friendly project index
├── hx                              # Direct executable wrapper
├── docs/                           # Guides, CLI reference, and architecture docs
├── site/                           # Interactive Vite + React docs & playground frontend
├── .github/workflows/              # ci.yml, pages.yml, docker-publish.yml, publish-pypi.yml
├── src/
│   └── heurix/
│       ├── cli.py                  # CLI entrypoint & path-safe file writer
│       ├── core/
│       │   ├── context.py          # ProjectContext IR & DeploymentTarget models
│       │   ├── indexer.py          # .gitignore-aware repo indexer & language scorer
│       │   ├── merger.py           # ruamel.yaml recursive AST merge & comment preservation
│       │   ├── validator.py        # Multi-doc pre-flight JSON schema validator
│       │   ├── drift.py            # Structural AST drift detection engine
│       │   ├── security.py         # hx check --security: workflow security audit rules
│       │   ├── lockfile.py         # GitHub Actions workflow lockfile (actions.lock) reader
│       │   └── pinning.py          # hx pin: resolve action tags to commit SHAs
│       ├── detectors/              # Modular language, infra & cloud providers
│       │   ├── base.py
│       │   ├── python_detector.py
│       │   ├── node_detector.py
│       │   ├── rust_detector.py
│       │   ├── go_detector.py
│       │   ├── cpp_detector.py
│       │   ├── docker_detector.py
│       │   ├── env_detector.py
│       │   └── cloud_detector.py
│       ├── synthesizers/           # Deterministic YAML generators
│       │   ├── base.py
│       │   ├── github_actions.py
│       │   ├── maintenance.py
│       │   └── kubernetes.py
│       └── ui/
│           ├── console.py          # Explain-tree and summary tables
│           ├── differ.py           # Terminal diff viewer
│           ├── prompts.py          # Interactive conflict resolution prompts
│           └── report.py           # hx check --format json / sarif report renderers
└── tests/                          # pytest suite (coverage gated in CI)
```

---

## Running Tests, Quality Gates & Site Build

```bash
# Run full test suite
.venv/bin/pytest -v

# Run every CI gate: ruff lint, ruff format check, mypy, and tests with coverage (85% floor)
make qa

# Check this repo's own workflows for drift and security issues (same as `make check` and CI)
.venv/bin/hx check --security

# Build docs & interactive playground locally
make site-build
```
