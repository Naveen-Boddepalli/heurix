# Changelog

All notable changes to Heurix (`hx`) are documented here.

## 1.1.0 — 2026-12-29

### Upgrading from 1.0.0

Repositories with their own templates in `.heurix/templates/` or `[engine] templates_dir` need `heurix[templates]` in new installs. The GitHub Action and Docker image include it.

New installs print plain text. To keep styled output, install `heurix[rich]`. Upgrading an existing environment in place usually keeps styling, because pip leaves Rich installed. Commands, flags, exit codes and JSON fields keep their meanings.

Several detection fixes change which jobs a new workflow gets. Run `hx generate --dry-run --diff` to review the effect on an existing repository.

### Changed

- The default Python installation is now under 2 MB, down from about 8 MB. It uses plain terminal output without Rich, Pygments or Markdown rendering dependencies, and needs Jinja2 only for a repository's own templates. Install `heurix[rich]` for styled output or `heurix[interactive]` for styling and arrow-key menus.

- The Docker image is based on Alpine and downloads about 26 MB, down from about 78 MB. It has `sh` but no longer `bash`.

### Fixed

- A mistake in a repository's own template now prints a clear error instead of a Python traceback.
- `hx generate` no longer deletes or rewrites a hand-written job because a step has a name like `Run tests (excluding WPT)` or `Build (release)`. Only the exact step names Heurix writes mark a job as its own.
- Projects in sample folders such as `testdata/` and `_examples/` no longer get their own CI jobs.
- Go files outside a module, such as syntax samples in `tests/`, no longer produce a Go job that fails without a `go.mod`. Heurix warns when it skips real source files.
- `hx check` and `hx generate` no longer report actions in a subfolder, such as `github/codeql-action/init`, as missing from `actions.lock`. The lockfile lists them by repository.
- Projects that pin Yarn 2 or later in `packageManager` now get a `corepack enable` step. Without it the runner's Yarn 1 refused to run and every job failed.
- Projects that use the `playwright` package only as a library, such as for Vitest's browser mode, no longer get an E2E job that finds no tests. When Vitest's browser mode is on, the test job installs the browsers it launches.
- C files beside Go files no longer add a C++ job to Go projects that have a Makefile.
- Python packages that keep pytest and other test tools in a requirements file, such as `requirements/test.txt`, now install that file in CI.
- Python packages described in `setup.cfg`, with a `pyproject.toml` that only names the build backend, are now installed in CI along with their test extra.
- Placeholder `test` scripts that only print a message and exit with an error, as in some starter templates, are no longer run in CI.
- Standalone scripts named like `test.py` no longer get a Python job that runs `unittest` and finds no tests.
- Compose services that share a port, such as plain and TLS versions of one server, no longer produce a job that can't start. Heurix runs the first and warns about the other.
- `hx check` no longer reports missing Node setup for a folder that also holds Rust or other code, when a workspace-wide job already covers its Node package.
- Python jobs no longer ask for versions that `ubuntu-latest` (now Ubuntu 26.04) can't install (3.9 and older) or that `requires-python` rules out. uv projects, custom runners and versions set in `.heurix.toml` keep them.
- Python jobs install an extra only when it is named for development or testing, contains pytest, or is `all`. Before, a project such as Scrapy got its first extra, an unrelated interactive shell.
- Folders that can't build on their own no longer get CI jobs: CMake files that another build includes, a `vcpkg.json` without a `CMakeLists.txt`, and a `package.json` that only sets the module type. A Makefile around a Python C extension no longer adds a C++ job.
- `hx` no longer crashes when its output uses a non-UTF-8 encoding, such as redirected output on Windows. Unsupported symbols print as `?`, and `hx scan` escapes them so its JSON keeps every name.
- Workflow and job defaults such as `shell: bash` no longer cause duplicate CI or false drift reports for standalone Node tests.
- `hx check` now reports drift when generated CI sets up Node but omits or disables the standalone `node --test` step.
- Heurix detects standalone JavaScript suites that import `node:test` without a `package.json`. It runs `node --test` without installing or caching dependencies, ignores hidden files and folders as Node does, and preserves existing workflows that already cover the suite on pushes and pull requests (#79).
- Angular projects that test with Karma now run it once in headless Chrome. Before, `ng test` kept watching for changes until the job timed out.
- Python packages with a `setup.py` and their extras in `setup.cfg` now install their test extra in CI.
- Projects that use `@playwright/test` only to launch browsers from another test runner no longer get an E2E job that fails.
- `hx generate` now also warns about actions missing from `actions.lock` when it creates a workflow the lockfile already lists.

## 1.0.0 — 2026-12-19

### Upgrading from 0.8.0

Keep your existing `.heurix.toml`. Run `hx generate --dry-run --diff` and review any changes before running `hx generate`. Then run `hx check`. The [1.x compatibility policy](docs/getting-started.md#upgrading-to-10) covers CLI scripts, reports and the GitHub Action.

### Fixed

- Bun projects with `.nvmrc` or `engines.node` no longer report missing Node versions immediately after generation or repair. Explicit Node setup steps still receive version checks.
- Scans now classify Vercel, Firebase and Netlify credentials as deployment secrets even without an environment template. Review any test configuration that used those names and use separate test credentials.
- Docker builds now fail if the wheel installation fails and verify that the runtime user can invoke `hx`.

## 0.8.0 — 2026-12-16

### Upgrading from 0.7.0

1. Run `hx generate --dry-run --diff` to review changes to generated jobs, then run `hx generate` to apply them. Check any custom environment values and preserved steps before committing.
2. For Kubernetes drift checks and repairs, set `include_k8s = true` under `[ci]` in `.heurix.toml`. Existing generated manifests can still be refreshed by `hx generate` without this setting.
3. Run `hx check --format markdown` to review drift. `hx fix --diff` **writes** repairs and shows the changes. Review the diff and run `hx check` again. Security and lockfile findings need separate attention.
4. To enable comments or fix pull requests, pin the Action to the 0.8.0 release commit once available. Remove any older `version` override or update it to `0.8.0`. Both modes are off by default.

### Added
- **The GitHub Action can comment on pull requests and open pull requests that fix drift.** `comment: true` posts the `hx check` report on a pull request and updates that one comment on later pushes. `fix-pr: true` runs `hx fix` on push, schedule or `workflow_dispatch` events and opens or updates a pull request from `heurix/fix`, and closes it once the drift is gone. GitHub's built-in `GITHUB_TOKEN` can't push changes to `.github/workflows/`, so pass a token with the Workflows permission as `token`. When a push is refused, the step says which permission is missing and the job summary shows the diff. Findings now fail the action's last step instead of the check step, so the comment and pull request come first.
- **`hx fix`** writes the changes `hx check` reports as drift without prompts. It writes Kubernetes manifests only when `.heurix.toml` sets `include_k8s = true`, the setting under which `hx check` checks them.
- **`hx check --format markdown`** prints the report as Markdown for pull request comments and job summaries.

### Changed
- **Kubernetes manifests only when the repository asks for them.** A Dockerfile alone no longer gets `k8s/`: 5 of the 30 test repositories got manifests nobody wanted, and bakerydemo's own Prettier check failed on one. Heurix generates them when `.heurix.toml` has a `[kubernetes]` (or `[k8s]`) section or `[ci] include_k8s = true`, or when `k8s/` already holds manifests Heurix wrote, so repositories that use them keep getting them. Otherwise `hx generate` says how to turn them on, and the interactive Kubernetes question isn't asked.
- **`typer` and `pydantic` are no longer dependencies.** The command line now uses a small built-in parser that follows the same rules (same flags, `--opt=value` and `-dy` forms, error messages and exit codes), and settings are checked by a small built-in model layer that gives the same `.heurix.toml` warnings as before. Together with 0.7.0's `jsonschema` and `questionary` changes, a fresh `pip install heurix` drops from 25 packages and about 42 MB to 9 packages and about 18 MB, with no compiled dependencies other than MarkupSafe's optional speed-up. `hx` starts about 100 ms faster, and the Homebrew formula no longer needs Rust to build. `--help` keeps the same layout, with small spacing differences.

### Fixed
- **Full-stack FastAPI tests** now build Vite assets in the Python job when the application serves them. For projects with a matching Compose browser service, the Ubuntu Playwright job starts the backend and mail service and waits for readiness.
- **Cloud comparisons** can follow a single push with `--manifest`. The harness records the selected commit IDs alongside results and collects colored failure logs without terminal controls.
- **Browser tests ran twice or without browsers.** When a Node package's `test` script runs Playwright or Cypress, Heurix runs it once with the browser setup. A dedicated E2E script takes precedence unless the test script also runs other commands.
- **Generated YAML failed the repository's own Prettier check.** bakerydemo's `npm run lint` runs `prettier --check` on every YAML file and rejected `k8s/secret.yaml` for its `"CHANGE_ME"`; Vercel Commerce's `test` script runs `prettier --check .`, which rejected the generated workflow's `version: '9'`, since Prettier prefers double quotes unless its config sets `singleQuote: true`. Secret manifests now write a plain `CHANGE_ME`, and when the repository uses Prettier (a `.prettierrc`, `prettier.config.*`, a `prettier` key or dependency in `package.json`) without `singleQuote: true`, the YAML Heurix writes quotes values as `"3.12"`. Merging into an existing file converts only the lines Heurix writes. Re-running `hx generate` requotes the generated lines. At [Commerce revision f7521d5](https://github.com/vercel/commerce/tree/f7521d57d29f0eb3d23c1399cf9bb299d61fcd21), the generated workflow passes Prettier. The repository-wide check still flags two unchanged upstream files, `components/cart/actions.ts` and `lib/shopify/index.ts`.
- **Example values appeared in builds.** Heurix skips placeholder defaults such as `[your-shop].myshopify.com` in environment templates and lists skipped keys in the reasoning log. Check existing workflow steps for old placeholders because the merger preserves extra environment entries.
- **Scripts that call Bun or Deno failed in npm, pnpm and yarn jobs.** Hono's bun adapter tests with `tsc -p tsconfig.json && bun test` inside a pnpm workspace, and its job failed with `bun: not found`. When a package's `test`, `build` or `lint` script runs `bun`, `bunx` or `deno` and its package manager is something else, the job now sets that runtime up (`oven-sh/setup-bun`, `denoland/setup-deno`) with the version from `packageManager`, `.bun-version`, `.dvmrc` or `.tool-versions`, or the latest release. Re-running `hx generate` adds the step.
- **Workspace packages were tested before the packages they import were built.** Hono's adapters depend on the root `hono` package through `workspace:*`, and its exports point at `dist/`, so all 8 adapter jobs failed with `TS2307: Cannot find module 'hono'`. A package's job in a Node workspace now has a `Build workspace dependencies` step after the install that builds the workspace packages it imports that have a `build` script: `pnpm --filter "<package>^..." run build` with pnpm, and `npm run build -w`, `yarn workspace <name> run build` or `bun --cwd <path> run build` for each one, in dependency order, otherwise. Re-running `hx generate` adds the step.
- **Clippy failed projects that don't use it.** ripgrep's CI never runs clippy, and Rust 1.100 added lints (`new_without_default`, `needless_lifetimes`) that made the generated `cargo clippy -- -D warnings` fail with 9 errors. The clippy step is now added only when the project enforces clippy: one of its workflows runs it, or it has a `clippy.toml` / `.clippy.toml` or a `[lints.clippy]` / `[workspace.lints.clippy]` table. Axum, which runs clippy in its CI, keeps the step. Re-running `hx generate` removes the `Lint code (rust)` step from projects without one of these, unless you edited it or marked it `# @heurix:preserve`; add a `clippy.toml` to get it back.
- **Go tests that run built binaries failed under `-cover`.** cli/cli's tests build `gh` and compare its stderr, and with `go test -cover` those binaries print `warning: GOCOVERDIR not set` on every run, so about 25 tests failed. The test step is now `go test -v -race ./...`. Coverage is a reporting choice; add `-cover` to the step and mark it `# @heurix:preserve` to keep it.

## 0.7.0 — 2026-12-10

Upgrading: these fixes come from running Heurix on 30 public repositories it had never seen. In 14 of them the generated workflow would have failed on its first run. Go projects now get a lint step only when they have a golangci-lint v2 config, and re-running `hx generate` removes the `golangci-lint v1.57` step that earlier versions added (mark it `# @heurix:preserve` to keep it). A repository whose only C/C++ files are sources with no CMake, Make, Conan or vcpkg file loses its C/C++ job. Python jobs get no test step when there are no tests to collect and no lint step for a linter the job doesn't install, and re-running `hx generate` removes such steps that earlier versions added unless you edited them or marked them `# @heurix:preserve`. A repository whose only Python files are scripts (no manifest and no tests) gets no Python job. A `pyproject.toml` with `[dependency-groups]` but no `uv.lock` or `[tool.uv]` now installs with pip instead of uv.

Merging into an existing workflow now changes only jobs Heurix generated. A job counts as Heurix's when the file starts with Heurix's header comment, or when the job has Heurix's `Checkout repository` step and a step named after what it does (`Run tests (node)`, `Lint code (python)`, ...). Any other job is yours, even one called `test`: it is left alone and Heurix adds its own job as `heurix-test`. If yours already does the job, put `# @heurix:preserve` on the line above its key and delete `heurix-test`. Existing `on:` blocks no longer gain a `paths:` filter unless `.heurix.toml` sets `[ci].paths` or `paths_ignore`. Kubernetes names now come from the `origin` remote's repository name instead of the checkout folder's: if the two differ, the next `hx generate` writes manifests under the new name, so delete the old documents.

Compose files now give CI only their backing services (databases, caches, queues, search engines, storage emulators), and only to the jobs whose code uses them. Re-running `hx generate` removes services such as a reverse proxy, an admin UI or the app's own image that earlier versions copied, and lists each one before writing; mark a `services:` key `# @heurix:preserve` to keep it. Build steps now get the same `env:` as the test step.

Workspaces get fewer, larger jobs. A Cargo workspace gets one root job running `cargo test --workspace` and `cargo clippy --workspace --all-targets` instead of a job per crate, with no `cargo build --release`. A Node workspace of more than 15 packages gets one root job (`pnpm -r --if-present run test`, or `npm run test --workspaces --if-present`), and smaller ones lose the jobs for test fixtures and for packages with no `test`, `build` or `lint` script. Re-running `hx generate` lists the per-package jobs it removes; mark one `# @heurix:preserve` to keep it. Dependabot gets one entry per shared lockfile instead of one per package. An `engines.node` range such as `>=16.9.0` now sets up Node `24.x` rather than `16.x`; pin an exact version in `engines` or `.nvmrc` to keep an older one.

Kubernetes Deployments now set `runAsNonRoot` only when the Dockerfile runs as a non-root user with a known UID; re-running `hx generate` removes the `runAsNonRoot: true` that earlier versions put on images that run as root, so those pods start. If your image's `USER` is a name such as `app`, set `[kubernetes] run_as_user` to its UID. Repositories that already have Kubernetes manifests, a Helm chart or a Kustomize overlay, or that build images from more than one directory, no longer get `k8s/` files unless `.heurix.toml` has a `[kubernetes]` section; existing files are left alone. uv jobs set the Python version on `astral-sh/setup-uv` instead of a separate `actions/setup-python` step, which re-running `hx generate` removes.

`hx check` no longer fails healthy repositories for how they write versions or where they test packages (see below). If your CI workflow isn't `ci.yml`, set `[ci] workflow = "tests.yaml"` instead of keeping a second `ci.yml` for Heurix. Repositories with a Renovate config no longer get `dependabot.yml`; an existing one is left alone.

### Changed
- **`jsonschema` is no longer a dependency.** Generated workflows, `dependabot.yml` and Kubernetes manifests are now checked against Heurix's schemas by a small built-in checker. This removes five packages from the install (`jsonschema`, `jsonschema-specifications`, `referencing`, `rpds-py` and `attrs`, about 3 MB), including `rpds-py`, which needs Rust to build from source. Schema errors now name where the problem is, for example `'runs-on' is a required property (at jobs.test)`.
- **Arrow-key prompt menus are now an optional extra.** `questionary` and what it pulls in (`prompt_toolkit`, `wcwidth`, about 10 MB) are no longer installed by default. Without them, prompts read a line of input: type the letter or number shown, or press Enter for the default. Multi-select prompts take numbers like `1,3`, `all` or `none`. Install `heurix[interactive]` to keep the arrow-key menus. `--yes` and non-terminal runs never prompt, as before.

### Fixed
- **An `engines` range picked the oldest Node it allowed.** Hono's packages declare `>=16.9.0` and got Node `16.x`, which pnpm 12 (pinned in Hono's `.tool-versions`) won't run on; Express got `18.x` and create-t3-app `18.x` / `20.x`, all end-of-life. A range now sets up `24.x` when it allows it, otherwise the newest LTS line inside it; exact pins (`"18"`) are kept. Workspace packages now use the root `.nvmrc`, `.node-version` or `.tool-versions` ahead of their own `engines` range.
- **Vite got 300 jobs.** Every workspace package got a job, including private fixtures under `__tests__` and `playground/`, so 226 jobs only ran `pnpm install`, in a 7,414-line workflow. Private packages in fixture and demo directories and packages with no `test`, `build` or `lint` script now get no job, and a workspace of more than 15 packages gets one root job that runs each script across the packages. Vite now gets 5 jobs.
- **Hono's own library wasn't tested.** A workspace root that is also a package got no job, so the `hono` package at the root of its workspace, with its `test` script, was left out. The root now gets a job for scripts of its own; scripts that run the packages (`turbo`, `pnpm -r`, `--filter`) stay out of it, since each package has its own job.
- **Cargo workspaces compiled once per crate.** ripgrep got 10 jobs and Axum 5, each running `cargo build --release` and then `cargo test`, which compiles everything twice, and Dependabot got a `cargo` entry per crate. A Cargo workspace now gets one job with `cargo clippy --workspace --all-targets -- -D warnings` and `cargo test --workspace --verbose`, and one Dependabot entry at `/`.
- **A uv workspace root got a job with nothing to test.** The FastAPI template's root `pyproject.toml` only declares `[tool.uv.workspace]` and dev tools, yet got a job that installed them and ran nothing. A uv workspace root with no `[project]` and no tests now gets no job; the members' jobs install from the shared `uv.lock` with `uv sync --frozen`.
- **Dependabot opened the same update once per package.** Packages that share a lockfile in a parent directory (pnpm, npm, Cargo and uv workspaces) now get one entry at the lockfile's directory, where Dependabot updates the whole workspace.
- **Kubernetes pods that never started.** Every Deployment set `runAsNonRoot: true`, but none of the Dockerfiles in the 30 repositories set a non-root `USER`, so the kubelet would have refused every pod. `readOnlyRootFilesystem` left no writable `/tmp`, and port 80 couldn't be bound without `NET_BIND_SERVICE`. The pod now gets `runAsNonRoot` and `runAsUser` from the final stage's `USER` (`10001`, `1000:1000`, `node`, a distroless `:nonroot` image) or `[kubernetes] run_as_user`, the container gets `emptyDir` volumes for `/tmp` (and nginx's `/var/cache/nginx` and `/var/run`), and a port below 1024 gets the `net.ipv4.ip_unprivileged_port_start` sysctl.
- **Kubernetes manifests next to the repository's own.** The voting app got a Deployment alongside its `k8s-specifications/`, and Spring PetClinic one alongside `k8s/petclinic.yml`. Manifests, Helm charts and Kustomize overlays now stop generation, and so do images built from more than one directory, which one Deployment can't run (the voting app's `vote/`, `result/` and `worker/`). `hx generate` names the reason; a `[kubernetes]` section in `.heurix.toml` generates the manifests anyway.
- **Vendored and tooling directories became projects.** Redis got a CMake job for its vendored `deps/hiredis`, and PetClinic's `.devcontainer/Dockerfile` triggered Kubernetes manifests and a Dependabot `docker` entry. `deps/`, `vendor/`, `third_party/`, `external/` and `extern/` no longer become packages, and Dockerfiles in hidden, test, example and demo directories (or named `Dockerfile.test`) aren't treated as the app's image.
- **A CI job with no steps.** PetClinic (Java) got a `test` job that only checked out the code and always passed. A repository with nothing Heurix can build or test now gets no CI workflow, and `hx generate` names what it found ("found pom.xml (Java (Maven)), which Heurix doesn't support yet"). `--allow-empty` on an empty repository still writes a scaffold job.
- **Playwright browsers named only in comments were installed.** The FastAPI template's config keeps Firefox, WebKit, Chrome and Edge projects commented out, yet the job installed all five browsers. `//` and `/* */` comments are now ignored, so it installs Chromium only.
- **Smaller setup fixes.** A `package.json` that starts with a byte-order mark is now read (it was reported as unparseable). `oven-sh/setup-bun` reads the version from `packageManager`, `.bun-version` or `.tool-versions` instead of always using `latest`. A `toolchain` line in `go.mod` sets the Go version. uv jobs set the Python version once, on `setup-uv`, instead of on both `setup-uv` and `setup-python`.
- **`hx check` read `engines` ranges as one version.** Express declares `>= 18` and tests Node 18 to 26, but `check` reported "node 18.x not found", because the range was read as `18.x` and the matrix held the integers `18` to `26`. A range from `engines.node` or `requires-python` now passes when any version the workflow sets up is inside it, and versions are compared by meaning (`18` matches `18.x`). Jobs that read the version from `node-version-file`, `python-version-file` or `go-version-file`, or from a step output, aren't compared (Hono, Axum). `pnpm/setup`'s `runtime: node@<version>` now counts as the Node version (Vite).
- **`hx check` demanded a job per package from repositories that test from the root.** ripgrep runs `cargo test --workspace`, and Hono runs `pnpm -r --filter "./adapters/*" run test`, yet `check` asked for a job in each member's directory (9 such findings for ripgrep, 8 for Hono, 296 for Vite). Workspace-wide commands (`cargo --workspace` / `--all`, `pnpm -r`, `pnpm --filter <path>`, `npm --workspaces` / `-w`, `yarn workspaces foreach`, `turbo`, `nx run-many`, `lerna run`) now cover their members. `package.json` scripts are followed, and commands are read from every workflow (Hono tests its adapters in `ci-adapters.yml`).
- **The CI workflow had to be `ci.yml`, and Dependabot was required.** Repositories whose CI is `tests.yaml` or `main.yml` (Flask, DRF, the MCP Python SDK, Rich) could only adopt the GitHub Action by adding a second workflow, and repositories that use Renovate (Vite, the Netlify starter) always failed on a missing `dependabot.yml`. The new `[ci] workflow` key names the CI workflow file, which `hx generate` merges into and `hx check` reads. A Renovate config now replaces `dependabot.yml`.
- **`hx check` and `hx generate` disagreed when nothing was detected.** For a docs-only repository `generate` refused to write anything while `check` demanded `ci.yml` and `dependabot.yml`; Deno's own repository got "Zero Drift". Both commands now share one check and name what they found ("Found deno.json (Deno); Heurix doesn't support that yet"). `check` then skips drift checks and exits 0; `--security` still audits existing workflows.
- **The Go lint step failed on almost every repository.** It pinned golangci-lint `v1.57`, which can't type-check current Go modules, and with no config golangci-lint's default linters flagged existing code. The step is now `golangci/golangci-lint-action@v9` with `version: latest`, added only when the module or a parent directory has a v2 config (`.golangci.yml`, `.yaml`, `.toml` or `.json` with `version: "2"`). A v1 config is skipped with a hint to run `golangci-lint migrate`, and the reasoning log `hx generate` prints says why a lint step is missing. `hx generate` lists the old step it removes under "no longer needed".
- **`actions/setup-node` failed in npm projects without a lockfile.** It was given `cache: npm`, which needs a lockfile. The cache is now set only when there is one.
- **Bun projects ran the wrong tests.** The `test` script ran as `bun test`, which is Bun's built-in test runner, not the script. It now runs as `bun run test`.
- **clang-tidy failed with no files to lint.** `clang-tidy -p build` is now `run-clang-tidy -p build`, which lints every file in `compile_commands.json`, and CMake configure steps export that file. Without a `CMakeLists.txt` there is no compilation database, so clang-tidy is skipped.
- **Python test steps that collected nothing failed the job.** Heurix fell back to `python -m unittest discover` and picked pytest whenever a `tests/` directory existed, even one holding C++ or Tcl. Both exit with status 5 when they find no tests. A test step is now generated only for `test_*.py` / `*_test.py` files (or a pytest config with `python_files`), `test*.py` modules unittest can reach, or Django tests, and pytest is added to the install when the job needs it. A workspace root no longer counts its members' tests, and E2E steps need Python files in `tests/e2e/` or `e2e/`.
- **Stray Python scripts got a Python job.** A build helper or seed script with no manifest and no tests created a job with a bare `pip` install. Such repositories now get no Python job, and the reasoning log says why.
- **`uv sync --all-groups` installed groups that can't coexist.** `[dependency-groups]` was taken to mean uv, and every group was installed, including Django REST framework's one-group-per-Django-version groups. Without `uv.lock` or `[tool.uv]`, groups now install with `pip install --group` (pip is upgraded first). uv projects install their default groups plus test and lint groups and the group that holds pytest, leaving out groups and extras named in `[tool.uv] conflicts`.
- **Linters the job never installed.** `ruff` or `flake8` ran whenever they were configured or mentioned, even when they only ran from pre-commit hooks. They now run only when the job installs them; otherwise the step is skipped and the reasoning log says why.
- **Requirement includes weren't followed.** `requirements.txt` with `-r requirements/production.txt` hid Django, so `manage.py test` wasn't used. Includes are now followed, dev and test requirement files (`requirements-dev.txt`, `requirements-test.txt`, `requirements/dev.txt`, ...) are installed with `requirements.txt`, and `runtime.txt` is read as a Python version source.
- **Installs that couldn't work.** A `pyproject.toml` project without `requirements.txt` cached pip without a dependency file, so `actions/setup-python` looked for `requirements.txt` and failed; it now caches on `pyproject.toml`. A `setup.py`-only project is now installed with `pip install -e .`. Pipenv jobs called `pipenv` without installing it, left out `[dev-packages]` (where pytest and linters usually are) and ran commands outside pipenv's virtualenv; they now run `pip install pipenv && pipenv install --deploy --dev`, prefix commands with `pipenv run`, and use `cache: pipenv` when there is a `Pipfile.lock`.
- **A hand-written job called `test` was taken over.** Heurix treated any job with an ID it generates as its own. In Express it removed the `os` × Node.js matrix, replaced `runs-on: ${{ matrix.os }}` and `node-version: ${{ matrix.node-version }}`, and reordered the jobs, leaving an invalid workflow, while the notice listed only `runs-on`. Heurix now updates only jobs it generated and adds its job as `heurix-<id>` next to yours (with `needs:` following it). `hx check` applies `[ci.runners]`, `[ci.steps]` and `[jobs.<id>]` to `heurix-<id>` rather than to your job.
- **Merges dropped what users added to Heurix's jobs.** In Heurix's own jobs, the user's matrix axes, `include` / `exclude` and other strategy keys are now kept (Heurix updates only `os` and the language version axis), values that use a matrix axis aren't replaced, and generated steps keep `id`, `if`, `shell`, `continue-on-error`, `timeout-minutes`, `working-directory` and extra `env` entries. Every value a merge still replaces or removes (`needs`, `services`, the working directory, matrix axes, step `with:` values, a different action) is listed before writing.
- **Existing triggers were changed.** The inferred monorepo `paths:` filter was added to existing `push` / `pull_request` triggers. Next to `paths-ignore` that made the workflow invalid, so GitHub never ran it (Hono), and elsewhere the repository's own jobs stopped running for changes outside the detected packages (Axum's `examples/`). An existing `on:` block is now kept as written unless `[ci].paths` or `paths_ignore` is set, and new workflows no longer get the no-op `paths: ['**']`.
- **Merges reformatted the whole file.** Lists were re-indented to Heurix's layout (every list in ripgrep's workflow moved), and blank lines before comments, comments at the end of a job's key line, and a leading `---` were dropped (pydantic, Axum, LangGraph). The merge now writes the file with its own indentation and keeps those lines, and running it twice gives the same bytes.
- **Jobs the merge didn't change were still rewritten.** A file has one main layout, but a job could use another: ripgrep's `docs` job and redis's sanitizer job indent their steps under `steps:` while the rest of the file doesn't, and those steps were moved to the main layout. LangGraph's prettier-style multi-line lists (`working-directory:` and `needs:` written as `[`, one item per line, `]`) were put on one line and a line holding only spaces was dropped, and Axum's `run :` became `run:`. Every key whose value the merge leaves unchanged is now written back exactly as it was, so the merge only adds lines in all four repositories.
- **`hx check` failed right after `hx generate` in Axum.** `axum-macros` pins a nightly in its own `rust-toolchain` file for its UI tests. The workspace job runs `cargo --workspace` from the root, where rustup uses the root's toolchain, so `generate` rightly set up `stable`, but `check` still expected the member's nightly. Members tested by the root job now count with the root's toolchain, and the reasoning log names the file that doesn't apply.
- **Kubernetes output changed from run to run.** Dockerfiles were read in an order that changed with Python's hash seed, so the port could come from a demo Dockerfile on one run and the root one on the next (Datasette). The root Dockerfile is now read first. App and container names came from the checkout folder, so clones in differently named folders produced different manifests; they now come from the `origin` remote.
- **`CI.yml` was handled differently on Linux and macOS.** On Linux, Heurix wrote `ci.yml` next to an existing `CI.yml`, so two CI workflows ran; on macOS it merged into `CI.yml`. A generated file now merges into an existing one whose name differs only in case or in `.yml` / `.yaml` (`CI.yml`, `ci.yaml`, `dependabot.yaml`) everywhere, and `hx check` reads that file.
- **Compose services that couldn't start.** Every image in a compose file became a service container on every job. A service with both `build:` and `image: backend:latest` was copied too, and a runner can't pull an image compose builds locally, so every job failed at "Initialize containers" (FastAPI full-stack template). Services with `build:` are now skipped, and only backing-service images (Postgres, MySQL/MariaDB, MongoDB, Redis, RabbitMQ, Kafka, Elasticsearch, MinIO, ...) are copied; traefik, adminer and mail catchers aren't.
- **Compose variables were copied literally.** Only a value that was entirely `${VAR}` or `${VAR:-default}` was resolved, so `${POSTGRES_PASSWORD:?Variable not set}` and `postgresql://postgres:${POSTGRES_PASSWORD:?...}@db:5432/app` reached the workflow as written. Interpolation now works anywhere in a value, including images and ports: defaults resolve, and a value that needs a variable from the shell drops its key. Postgres services then get CI credentials, and MySQL/MariaDB services get `MYSQL_ROOT_PASSWORD`.
- **Compose services went to every job.** Node frontends and packages got the Python backend's database. A compose service now goes to the jobs for the code of the built services that `depends_on` or `links` it (the voting app's redis goes to `vote`, its Postgres to `result`). A service nothing depends on still goes to every job.
- **The build ran without the env the tests got.** Values from `.env.example` were set only on the test step, so `next build`, which ran first, had no `SHOPIFY_*` settings (Vercel Commerce). The build step now gets the same `env:` as the test step.
- **C/C++ jobs were generated for repositories with nothing to build.** A C extension in a Python package or vendored sources gave a CMake job with no `CMakeLists.txt`. A root C/C++ job now needs `CMakeLists.txt`, a Conan or vcpkg manifest, or a `Makefile` next to the sources.

## 0.6.0 — 2026-12-02

Upgrading: a repository with no Node version file now gets Node `24.x` instead of the end-of-life `20.x`; add `.nvmrc` to keep another version. A repository with `netlify.toml` gains a `deploy_netlify` job; set `[ci] include_deploy = false` if Netlify already builds from Git. With `default_branch` set explicitly, new workflows trigger on that branch only (an existing `on:` block is kept as you wrote it).

### Added
- **Netlify deploys.** `netlify.toml` is detected as a deployment target (with functions and edge functions noted), adds the `NETLIFY_AUTH_TOKEN` and `NETLIFY_SITE_ID` secrets, and gets a `deploy_netlify` job that sets up the root Node project and runs `npx netlify-cli@27 deploy --build --prod` after the test jobs pass on the default branch.
- **`[ci] include_deploy`** (default `true`) turns generated deploy jobs off, for hosts that build from Git or workflows with their own deploy job.
- **More Node version sources:** `.tool-versions` (`nodejs` or `node`, as the README already promised) and `NODE_VERSION` in `netlify.toml` `[build.environment]`. An `.nvmrc` Heurix can't read (`lts/*`) now falls through to the next source instead of the default.

### Changed
- **Node defaults to `24.x`**, the current Active LTS line. Node 20 reached end of life in April 2026.
- **Playwright installs only the browsers the tests launch.** Heurix reads `browserName`, `channel`, `devices[...]` and `chromium/firefox/webkit.launch` from `playwright.config.*` and from the files the E2E script runs. `chromium.launch({ channel: 'chrome' })` installs `chrome` only. With nothing named, every browser is installed as before.
- **An explicit `default_branch` is the only trigger branch.** `main` and `master` are both used only when it isn't set.
- The `hx init` template explains that `pin_actions` applies `[ci.action_shas]` and that `hx pin` pins every action.

### Fixed
- **Comments above preserved steps and custom jobs were lost on `hx generate`.** Only the `# @heurix:preserve` line came back; the comment lines after it, comments above a generated step, and the whole comment block above a custom job were dropped when the item before them was regenerated. They are now kept above the step or job they describe, along with comments just inside a job.

## 0.5.0 — 2026-11-30

Upgrading: `hx check` reports the same drift as before unless you add `--security`. One new error can appear: in a repository with `.github/workflows/actions.lock`, `hx check` now fails when a locked workflow uses an action that has no lock entry, because GitHub would fail that run anyway. This release is also the first one you can use as a GitHub Action (`uses: Naveen-Boddepalli/heurix@<commit-sha>  # v0.5.0`).

### Added — workflow security audit
- **`hx check --security` audits every workflow.** It reports `permissions: write-all` and jobs running with the default token, third-party actions and reusable workflows not pinned to a commit SHA, `pull_request_target` and `workflow_run` triggers, checking out pull request code in them, template injection of attacker-controlled values (`${{ github.event.issue.title }}`, commit messages, `github.head_ref`) into scripts, `actions/checkout` keeping the job token, and `secrets: inherit`. Rule IDs match zizmor's, and `# hx: ignore[rule-id]` or `# zizmor: ignore[rule-id]` on a line silences that finding. Heurix's generated workflows have no findings except third-party tags, which `hx pin` clears.
- **`hx check --format json|sarif`.** JSON gives scripts a stable report. SARIF 2.1.0 uploads to GitHub code scanning with `github/codeql-action/upload-sarif`, with security severity scores for security rules. Scan warnings go to stderr so stdout holds only the report.

### Added — GitHub Action
- **`uses: Naveen-Boddepalli/heurix@<sha>`.** The repository is now a composite GitHub Action that installs Heurix and runs `hx check`. Inputs: `path`, `security` (default `true`), `format`, `output-file`, `fail-on-findings` (set to `false` to upload a SARIF report before failing) and `version`. It installs the Heurix version at the pinned ref unless `version` is set, and sets an `exit-code` output.

### Changed
- Heurix's own workflows are pinned to commit SHAs and no longer keep checkout credentials.

### Added — action pinning and workflow lockfiles
- **`hx pin` pins workflow actions to commit SHAs.** It rewrites `uses: actions/checkout@v7` to `uses: actions/checkout@<sha>  # v7` in every `.github/workflows/*.yml`, editing line by line so comments and layout are kept. Refs are resolved with `git ls-remote` (no token, no API rate limit). `--dry-run` previews the changes. A ref that can't be resolved is reported and the command exits with 1. This is Heurix's only command that uses the network.
- **GitHub Actions workflow lockfiles (`.github/workflows/actions.lock`).** `hx check` reports an error when a workflow listed in the lockfile uses an action that has no lock entry, because GitHub fails that run at job start. `hx generate` keeps every existing ref in a locked workflow, even an older one, reuses locked refs for new steps, and lists the new actions to lock with `gh actions-lock`. `hx pin` defers to `gh actions-lock` in repositories with a lockfile.

### Fixed
- **Tests ran twice after a repository gained or lost a language.** A repository with one root language gets a `test` job, and one with several gets `test-<language>` jobs. When that changed, regenerating `ci.yml` kept the old job as if you had written it, so a repository that added Node to Python ran its Python tests in both `test` and `test-python`. Heurix now recognizes a job it generated under an earlier ID: it merges that job into the job that replaces it (your added steps and `# @heurix:preserve` markers carry over), removes it when nothing it tested is generated any more (going from several languages back to one drops `test-node`), and updates `needs:` in your own jobs to match. `hx generate` lists each renamed or removed job before writing. Jobs you wrote, and any job with `# @heurix:preserve` on or above its key, are left alone.

## 0.4.0 — 2026-11-22

Upgrading: an existing `ci.yml` regenerates exactly as before. To add least-privilege `permissions`, a `concurrency` group, job timeouts and `persist-credentials: false` to it, set `[ci] harden = true` in `.heurix.toml`, run `hx generate`, and review the list of added keys. Give any job you wrote that pushes, comments or deploys with the job token its own `permissions:` block.

### Added — hardened workflows
- **New workflows are hardened by default.** Generated `ci.yml` files now include a `concurrency` group per branch or PR (a new push cancels a superseded pull-request run, but never a run on a pushed branch, so deploys aren't interrupted), `timeout-minutes` on every job (default 60, set with `[ci].timeout_minutes`), and `persist-credentials: false` on checkout, alongside the existing `permissions: contents: read`.
- **`[ci] harden = true` hardens an existing workflow.** It adds whichever of `permissions`, `concurrency`, job `timeout-minutes` and checkout `persist-credentials: false` are missing, and `hx generate` lists each one before writing. Values you already set are never replaced, and jobs you wrote yourself are left alone. Without `harden`, an existing workflow keeps exactly the hardening it has, because adding `permissions: contents: read` can break a job that pushes or deploys with the job token.

### Fixed
- **Crash on unusual `vercel.json`, `firebase.json` or `.firebaserc`.** A file holding valid JSON that isn't an object (an array, a number, `null`), or a non-string project `name` / `default`, made `hx scan`, `hx generate` and `hx check` abort with a traceback. These files are now ignored with a warning, and the repository name is used as the project ID. Invalid JSON in them now prints a warning instead of being skipped silently.
- **`hx generate` undid Dependabot's action bumps.** Heurix configures Dependabot for `github-actions`, but regenerating reset every generated step's `uses:` to Heurix's default, so a bump such as `astral-sh/setup-uv@v5` → `@v10` was reverted with no notice. Generated steps now keep an existing ref that is newer than the default, or that isn't a version tag (a commit SHA keeps its `# v1.2.3` comment, a branch is left alone), and older refs are still upgraded. Refs set in `.heurix.toml` (`[ci].action_versions`, `[ci].action_shas`) always apply.

### Changed
- **Default action versions:** `astral-sh/setup-uv@v10.4.0` (was `v5`; setup-uv no longer publishes floating major tags, so the full tag is used) and `pnpm/action-setup@v6` (was `v4`). Both accept the same inputs Heurix passes.
- The docs listed outdated defaults for `setup-python`, `setup-node` and `setup-go`; they now match what Heurix generates.

## 0.3.1 — 2026-11-20

Upgrading: re-run `hx generate` if a workflow keeps steps with full-line `# @heurix:preserve` markers. Steps that earlier versions overwrote are not restored, so check those steps against your own copy.

### Fixed — `# @heurix:preserve` on workflow steps
- **Preserved steps after a `with:` block were overwritten.** A full-line `# @heurix:preserve` above a step that follows a step ending in a mapping (such as `actions/setup-python` with `with: python-version`) was not recognized, so `hx generate` replaced the step and dropped the directive. Directives are now read from the source lines directly above each step, however the previous step ends.
- **Preserve after a `run: |` block applied to the wrong step.** The directive froze the block-scalar step above it instead of the step it was written for.
- **Adjacent preserved steps gained a duplicate directive on every run.** Two consecutive steps each with a full-line `# @heurix:preserve` got an extra marker above the second one each time `hx generate` ran.
- **A new generated step inserted next to a preserved step could be frozen.** The directive meant for the following step was left above the inserted step, so later runs treated that generated step as preserved and stopped updating it.

### Development
- Pull requests are now gated on `ruff check`, `ruff format --check`, `mypy`, and an 85% test coverage floor. Run them all locally with `make qa`.
- Timing benchmarks are marked `perf` and run in a separate step without coverage tracing, so they no longer fail on CI runners slowed by tracing.

## 0.3.0 — 2026-11-17

### Added
- **CI path filters in `.heurix.toml`.** `[ci].paths` sets which files trigger CI (and replaces the inferred monorepo filter). `[ci].paths_ignore` skips CI when only matching files change, e.g. `["docs/**", "**/*.md"]`. Both apply to `push` and `pull_request`. If a `paths` list also exists, the ignores are folded into it as `!pattern` entries, because GitHub doesn't allow `paths` and `paths-ignore` together. When either key is set, regenerating updates the filters in an existing `ci.yml`.

## 0.2.2 — 2026-11-16

First release since 0.2.0 (0.2.1 was never published), so this also includes the 0.2.1 changes listed further down.

Upgrading: re-run `hx generate`. It now lists any existing value it is about to replace, so review that list. Then run `hx check` to confirm there's no drift.

### Fixed — generated CI that would fail
- **Duplicate backing services.** When a database appeared in your dependencies (`psycopg`, `redis`) *and* in `docker-compose.yml`, the workflow got two containers on the same host port (e.g. `postgres` and `db` on 5432), so the job could not start. Heurix now merges them into one service, keeping your compose image.
- **Compose-only Postgres.** Postgres services without `POSTGRES_PASSWORD` were refused by the official image, and `DATABASE_URL` pointed at a `test_user`/`test_db` that did not exist. Heurix now fills in credentials, and `DATABASE_URL` always matches the service.
- **Compose services without `ports:`** now publish their standard port (5432, 6379, 27017), so tests can reach them on `localhost`.
- **Compose variables:** `${VAR:-default}` resolves to its default; a bare `${VAR}` is skipped instead of being copied literally.
- **Flat-layout Python projects:** tests now run as `python -m pytest` (or `uv run` / `poetry run python -m pytest`), so `from app import ...` works when `app.py` sits next to `tests/`.
- **Monorepo path filters** now include root files (`'*'`) and `.github/workflows/**`, so lockfile, `turbo.json`, and workflow edits still trigger CI.
- **Cargo workspace caching:** member jobs cache the shared `./target` (`. -> target`) instead of a path that never existed.
- psycopg 3 now provisions Postgres; pnpm and Poetry setup steps are now in the right order; re-runs are stable.

### Fixed — security
- Deploy credentials (`VERCEL_*`, `FIREBASE_*`, `[secrets].deploy`) are no longer written to `k8s/secret.yaml`, which the app pod loads via `envFrom`.

### Changed
- **Kubernetes manifests are generated only for containerized repos** (a Dockerfile, or an explicit `[kubernetes]` policy). A detected framework alone no longer produces a Deployment for an image nothing builds. Existing `k8s/` files are left untouched.
- **`hx init`** sets `include_k8s` based on whether `k8s/deployment.yaml` already exists, so creating a policy no longer makes `hx check` fail on missing manifests.

### Added
- **Replacement notices:** `hx generate` lists every hand-edited value it would replace (a managed job's `runs-on`, a generated step's `run:` command) before writing.
- **Key-level preserve:** put `# @heurix:preserve` at the end of a `runs-on`, `services`, `needs`, or `strategy` line to keep your value. Preserve comments also keep their indentation now.
- **`hx check` catches port collisions:** it reports services in one job that bind the same host port, which catches workflows generated by earlier versions.
- **Visible parse warnings:** an unparseable `package.json` or `pyproject.toml` now prints a warning, even with `--no-explain`.
- **Invalid policy fails the gate:** `hx check` exits 1 with an "Invalid Policy" error when `.heurix.toml` cannot be parsed, instead of silently ignoring it.
- The malformed-YAML recommendation no longer mentions a nonexistent `hx generate --force`.

### From 0.2.1 (unreleased)
- `kubernetes.image_tag` policy, falling back to `IMAGE_TAG` / `APP_VERSION`, then `:latest`.
- Service connection URLs (`DATABASE_URL`, `MONGO_URL`, `MONGODB_URI`, `REDIS_URL`) point at the provisioned service containers, with a validated `[ci.env]` override.
- Default action versions: `actions/checkout@v7`, `actions/setup-python@v7.1.0`, `actions/setup-node@v7`, `actions/setup-go@v7`.

## 0.2.0 — 2026-11-14

- Monorepo topology and multi-job CI, Jinja2 templates, `.heurix.toml` policy, interactive prompts, diff viewer, and pre-commit hook.
