# Deep Heuristics Matrix

Heurix uses eight modular, deterministic detectors (`BaseDetector` subclasses) that read the `.gitignore`-aware in-memory file index (`RepoIndexer`) and populate a shared `ProjectContext` Intermediate Representation (IR).

## 1. Python (`PythonDetector`)

- **Trigger signals:** `pyproject.toml`, `requirements.txt`, `Pipfile`, `setup.py`, `setup.cfg`, `uv.lock`, `poetry.lock`, or test files (`test_*.py`, `*_test.py`, or `test*.py` inside a package). Python scripts alone (build helpers, seed data, doc tools) don't add a job, because there is nothing to install or test.
- **Version pinning:** Checks `.python-version`, `.tool-versions`, `runtime.txt` (`python-3.12.1`), and `pyproject.toml` (`project.requires-python` or `tool.poetry.dependencies.python`). Defaults to `3.12`.
- **Package managers & lockfiles:**
  - `uv.lock` → `uv sync --frozen`, or `uv sync` for `[tool.uv]` without a lockfile (uses `astral-sh/setup-uv@v10.4.0` with cache enabled and `python-version` set; uv installs that Python, so there is no separate `actions/setup-python` step). uv installs its default groups (`dev`, or `[tool.uv] default-groups`); Heurix adds `--group` for `test`, `tests`, `testing`, `lint` and `linting` groups, and for the group that holds pytest when no other installed group does. Groups and extras named in `[tool.uv] conflicts` are left out; otherwise every extra is installed with `--all-extras`. `--all-groups` is never used: it pulls in docs toolchains, and groups that pin different Django or Python versions can't be installed together.
  - `poetry.lock` → `poetry install --no-interaction` (uses `snok/install-poetry@v1`)
  - `Pipfile.lock` → `pip install pipenv && pipenv install --deploy --dev` (with `cache: pipenv`); a `Pipfile` without a lock → `pipenv install --dev` and no cache. Commands run with `pipenv run`.
  - `requirements.txt` → `pip install -r requirements.txt`, plus `requirements-dev.txt`, `requirements-test.txt` or `requirements/{dev,development,test,tests,testing}.txt` when they exist and `requirements.txt` doesn't already include them. `-r` includes are followed (relative to each file) to find frameworks and installed tools; `-c` constraints install nothing.
  - `pyproject.toml` → `pip install -e '.[dev]'` / `'.[test]'` / `'.'`. `[dependency-groups]` (PEP 735) is a packaging standard, not a uv signal: without `uv.lock` or `[tool.uv]` the `dev`, `test` and `lint` groups are installed with `pip install --group`, after upgrading pip to a version that supports it.
  - `setup.py` alone → `pip install -e .`
- **Frameworks:** `FastAPI`, `Streamlit`, `Django`, `Flask`.
- **Tests:** a test step is generated only when there is something to collect, because pytest and, since Python 3.12, unittest exit with status 5 when they find no tests. `test_*.py` / `*_test.py` files (or a pytest config with `python_files` or `--doctest-modules`) → `python -m pytest`, adding `pytest` to the pip install (or running `uv run --with pytest`) when the job doesn't already install it. Django with `manage.py` and no `pytest-django` → `python manage.py test`. Only `test*.py` modules inside packages → `python -m unittest discover`. A workspace root doesn't count its members' tests, and a uv workspace root with no `[project]` and no tests of its own (`[tool.uv.workspace]` with only dev tools, as in the FastAPI template) gets no job: its members do, installing from the shared `uv.lock` with `uv sync --frozen`. E2E steps need Python files in `tests/e2e/` or `e2e/`.
- **Linters:** `ruff check .` or `flake8 .` only when the job installs ruff or flake8 (or a flake8 plugin). A linter that is configured but only runs from pre-commit hooks or an uninstalled requirements file is skipped, and the reasoning log says why. Commands are prefixed with `uv run`, `poetry run` or `pipenv run` when using isolated environments.
- **Upgrading:** re-running `hx generate` removes the test, lint and E2E steps that Heurix 0.6.0 and earlier generated when the regenerated job has none, as long as they are unedited and not marked `# @heurix:preserve`.
- **Backing services inferred:** `psycopg2` / `asyncpg` / `postgresql` / `pgvector` → `postgres:16-alpine` (port 5432); `redis` / `aioredis` / `celery` → `redis:7-alpine` (port 6379).

### FastAPI with a Bun and Vite frontend

For a uv backend that serves `backend/app/frontend`, Heurix checks whether the Bun package in
`frontend/` writes its Vite build to that directory. The Python job installs and builds the UI
in its own checkout before importing the application. When the project defines a Compose backend
and database and provides `backend/scripts/prestart.sh`, the job runs that script before pytest.
Both steps use the job's PostgreSQL connection or the explicit `[ci.env]` override.

For an Ubuntu browser job, Heurix looks for a health-checked backend in `compose.yml` and a
Playwright build in `compose.override.yml` that sets `PLAYWRIGHT_BASE_URL` and depends on
`backend` and `mailpit`. With the matching Bun test script, Dockerfile and prestart script,
CI builds the images, initializes the database, waits for services, runs the browser suite in
the Playwright container and brings the stack down even after a failed test.

## 2. Node.js / TypeScript (`NodeDetector`)

- **Standalone Node tests** — Without a root or workspace package, Heurix looks for an explicit `node:test` import or `require` in a file that `node --test` discovers. Examples include `test/example.js`, `api.test.mjs` and `test-api.cjs`. The job runs `node --test` without a package install, lockfile cache or npm Dependabot entry.
- **Existing CI** — When this suite is the only CI requirement and the repository uses the default Node version and no custom policy, `hx generate` and `hx check` recognize an existing workflow covering unfiltered pushes and pull requests. A job must check out the repository and run the full suite at the root. Heurix resolves `shell` and `working-directory` independently, giving step settings precedence over job and workflow defaults. It recognizes `bash` and `sh` when a shell is specified. A command such as `node --check app.js && node --test` stays intact. Conditional steps, filtered test runs and steps that ignore failures do not establish coverage.
- **Trigger signals:** `package.json`, `.nvmrc`, `.node-version`, `pnpm-lock.yaml`, `yarn.lock`, `bun.lockb`.
- **Version pinning:** Checks `.nvmrc`, `.node-version`, `.tool-versions` (`nodejs` or `node`), `package.json` `engines.node`, then `NODE_VERSION` in `netlify.toml` `[build.environment]`. Defaults to `24.x`, the current Active LTS line. An exact `engines.node` pin (`"18"`, `"18.x"`) is used as written. A range sets up `24.x` when the range allows it (`>=16.9.0`), otherwise the newest LTS line inside it (`>=18 <21` → `20.x`), and the lowest version it names only when no LTS line fits; `"18 || 20 || 22"` becomes a matrix. A workspace package uses the root `.nvmrc`, `.node-version` or `.tool-versions` ahead of its own `engines` range, which only says what it accepts.
- **Package managers:**
  - `pnpm-lock.yaml` → `pnpm i --frozen-lockfile` (`pnpm/action-setup@v6` + `cache: 'pnpm'`)
  - `yarn.lock` → `yarn install --frozen-lockfile` (`cache: 'yarn'`)
  - `bun.lockb` / `bun.lock` → `bun install --frozen-lockfile` (`oven-sh/setup-bun@v2`, with `bun-version-file` pointing at a `package.json` whose `packageManager` is `bun@…`, a `.bun-version`, or a `.tool-versions` with a `bun` line, and `latest` otherwise); the `test` script runs as `bun run test`, because `bun test` is Bun's own test runner
  - `package-lock.json` → `npm ci` (`cache: 'npm'`)
  - No lockfile → `npm install` (`pnpm install` with only `pnpm-workspace.yaml`), with no `cache:` on `actions/setup-node`, which fails the job when caching is on and there is no lockfile to key it on
- **Monorepo topology:** Detects `pnpm-workspace.yaml`, `turbo.json`, `nx.json`, or `package.json` `workspaces`, enumerating sub-packages and adding path triggers.
  - **Which packages get a job.** A package with no `test`, `build` or `lint` script gets none, and neither does a private package under a fixture or demo directory (`__tests__`, `__fixtures__`, `fixtures`, `test`, `tests`, `e2e`, `playground`) or anything under `node_modules/`.
  - **Up to 15 packages:** a job per package. The root gets a job too when it has `test`, `build` or `lint` scripts of its own (a library at the root of its workspace, as in Hono); root scripts that run the packages (`turbo`, `nx run-many`, `lerna run`, `pnpm -r`, `--filter`, `npm --workspaces` / `-w`, `yarn workspaces foreach`, `yarn workspace <name>`, `bun --filter`) are left out of it, because each package already has a job.
  - **Workspace dependencies:** a package's job first builds the workspace packages it imports that have a `build` script (and what they import), since their entry points are usually build output such as `dist/`. With pnpm, only `workspace:` dependencies count, and the step runs `pnpm --filter "<package>^..." run build`; npm, yarn and Bun link any dependency a workspace package is named after, and build them in dependency order with `npm run build -w <path>`, `yarn workspace <name> run build` or `bun --cwd <path> run build`. The step runs from the repository root, after the install step.
  - **Other runtimes in scripts:** when a package's `test`, `build` or `lint` script runs `bun`, `bunx` or `deno` (Hono's bun adapter: `tsc && bun test`) and the package manager is something else, its job sets that runtime up with `oven-sh/setup-bun` or `denoland/setup-deno`, reading the version from `packageManager`, `.bun-version`, `.dvmrc` or `.tool-versions` (otherwise the latest Bun, or Deno `v2.x`).
  - **More than 15 packages:** one root job. With pnpm it runs `pnpm -r --if-present run test` (and `build`, `lint`), with npm `npm run test --workspaces --if-present`; `--include-workspace-root` is added when the root has its own script for that step. Yarn and Bun have no such flag, so their workspaces get one job only when the root scripts already run the packages (`turbo run test`), and a job per package otherwise. A package with E2E tests keeps its own job.
  - **Dependabot:** packages that share the root lockfile get one `npm` entry at `/`, which updates the whole workspace.
- **Frameworks, test runners & services:** `Next.js`, `Express`, `NestJS`, `Vite`, `Nuxt`; `vitest`, `jest`, `playwright` (the generated job installs only the browsers named by `browserName`, `channel`, `devices[...]` or `chromium/firefox/webkit.launch` in `playwright.config.*` or the files the E2E script runs, ignoring commented-out projects, or every browser when none is named); a `test` script that runs Playwright or Cypress (`bunx playwright test`) runs once, where the browsers are installed: in the E2E job when there is one (a `test:e2e` / `e2e` script takes precedence unless the `test` script chains other commands), otherwise as E2E steps in the package's own job; infers `postgres` (from `pg`, `prisma`, `typeorm`), `redis` (from `ioredis`, `redis`, `bullmq`), and `mongodb` (from `mongoose`, `mongodb`).

## 3. Rust (`RustDetector`)

- **Trigger signals:** `Cargo.toml`, `rust-toolchain.toml`.
- **Version pinning:** Extracts `toolchain.channel` from `rust-toolchain.toml` or `rust-toolchain` (defaults to `stable`).
- **Frameworks:** `Actix-Web`, `Axum`, `Rocket`.
- **Synthesized commands:** `cargo fetch`, `cargo clippy -- -D warnings`, `cargo build --release`, `cargo test --verbose` paired with `dtolnay/rust-toolchain@stable` and `Swatinem/rust-cache@v2`.
- **Clippy:** the clippy step is added only when the project shows it keeps clippy clean: a step in one of its workflows runs clippy (Heurix's own `Lint code (rust)` step doesn't count), or it has a `clippy.toml` / `.clippy.toml` or a `[lints.clippy]` / `[workspace.lints.clippy]` table in `Cargo.toml`. Otherwise there is no clippy step, since each Rust release adds lints that would fail `-D warnings` in code nobody has run clippy on; the reasoning log says so.
- **Cargo workspaces:** a root `Cargo.toml` with `[workspace]` gets one job at the root running `cargo clippy --workspace --all-targets -- -D warnings` (when clippy is enforced, as above) and `cargo test --workspace --verbose`, instead of a job per crate that compiles the shared dependencies again each time. There is no release build, since `cargo test` already compiles the code. Dependabot gets one `cargo` entry at `/`. The toolchain comes from the root; a member's own `rust-toolchain` file doesn't apply when Cargo runs from the root.

## 4. Go (`GoDetector`)

- **Trigger signals:** `go.mod` or `*.go` files.
- **Version pinning:** Parses the `go <version>` directive from `go.mod` (defaults to `1.22`). A `toolchain go1.27.4` line sets up that release instead, and `hx check` then accepts any version from the `go` line on, since that is the module's minimum.
- **Frameworks:** `Gin`, `Echo`, `Fiber`.
- **Synthesized commands:** `go mod download`, `go build -v ./...`, `go test -v -race ./...` paired with `actions/setup-go@v7`.
- **Linting:** a lint step (`golangci/golangci-lint-action@v9` with `version: latest`) is added only when the module or a parent directory has a golangci-lint v2 config: `.golangci.yml`, `.golangci.yaml`, `.golangci.toml` or `.golangci.json` with top-level `version: "2"`. Without a config, golangci-lint's default linters usually fail a codebase that wasn't written for them. A v1-format config needs golangci-lint v1, whose last release can't type-check current Go, so it is skipped with a hint to run `golangci-lint migrate`. Re-running `hx generate` removes the `golangci-lint v1.57` step that Heurix 0.6.0 and earlier generated, unless it is marked `# @heurix:preserve` or was edited by hand.

## 5. C / C++ (`CppDetector`)

- **Trigger signals:** `CMakeLists.txt`, `conanfile.txt`, `conanfile.py`, `vcpkg.json`, or a `Makefile` next to `*.cpp`/`*.cc`/`*.hpp`/`*.c`/`*.h` files. Source files alone (a C extension in a Python package, vendored code) don't add a C/C++ job, because there is nothing to build them with.
- **Version & build tools:** Detects `CMAKE_CXX_STANDARD` (`c++17`, `c++20`, etc.) from `CMakeLists.txt`, `Conan`, `vcpkg`, `CMake` (exporting `compile_commands.json`), or `Make`.
- **Linters & tests:** `.clang-tidy` with a `CMakeLists.txt` → `run-clang-tidy -p build`, which lints every file in `compile_commands.json` (installed via `apt`, run after the build, and the CMake configure step gets `-DCMAKE_EXPORT_COMPILE_COMMANDS=ON` if it lacks it). Without CMake there is no compilation database, so clang-tidy is skipped. Tests run with `ctest --test-dir build --output-on-failure`.

## 6. Docker & Compose (`DockerDetector`)

- **Vendored code:** `deps/`, `vendor/`, `vendored/`, `third_party/`, `external/` and `extern/` hold third-party code with its own build, so they never become packages or jobs (Redis's `deps/hiredis`), unless a workspace file lists them.

- **Dockerfile parsing:** Extracts final-stage `FROM <base_image> [AS <target>]`, `USER`, `EXPOSE <ports>`, and `HEALTHCHECK` presence. Dockerfiles that don't build the application are skipped: dev containers and anything in a hidden directory (`.devcontainer/`, `.github/`), test, example, demo and sample images (`tests/`, `e2e/`, `examples/`, `demos/`, `Dockerfile.test`), and vendored code.
- **Compose parsing:** Reads the services in a root `docker-compose.yml`, `docker-compose.yaml`, `compose.yml` or `compose.yaml` and turns backing services into CI `services:` containers with their image, environment variables and ports.
  - **Only backing services.** Databases (Postgres, MySQL/MariaDB, MongoDB, SQL Server, ClickHouse, Cassandra, ...), caches (Redis, Valkey, Memcached), queues (RabbitMQ, Kafka, NATS), search engines (Elasticsearch, OpenSearch, Meilisearch) and storage emulators (MinIO, LocalStack, Azurite). Reverse proxies, admin UIs, mail catchers and other images are skipped. A service with `build:` is skipped even when it names an `image:`, because that image exists only after `docker compose build`.
  - **Interpolation.** Values are resolved as compose would with every variable unset, since a runner has no shell environment or `.env` file: `${VAR:-default}` and `${VAR-default}` become the default, `${VAR:+alt}` becomes empty, and `$$` is a literal `$`. A value that needs a variable (`${VAR}`, `$VAR`, `${VAR:?error}`, `${VAR?error}`, also inside a longer string) drops that key; an image that needs one drops the service. Postgres services then get CI credentials, and MySQL/MariaDB services a `MYSQL_ROOT_PASSWORD`, when the compose file left them to the shell.
  - **Which jobs get a service.** A service goes to the jobs for the code of the built services that depend on it (`depends_on` or `links`), matched by the Dockerfile's directory and then the build context. When only services without a job depend on it (a worker in an unsupported language), no job gets it. A service nothing depends on goes to every job. Services inferred from a package's dependencies stay with that package's job.

## 7. Environment & Secrets (`EnvDetector`)

- **Trigger signals:** `.env.example`, `.env.template`, `.env.sample`, `.env.dist`, `.env.local.example`.
- **Classification:** Variable keys containing `SECRET`, `PASSWORD`, `TOKEN`, `KEY`, `AUTH`, `PRIVATE`, `CREDENTIAL`, or `CERT` are wired to `${{ secrets.<KEY> }}` and referenced in Kubernetes `secretRef`. Non-sensitive defaults are populated into `env:` and Kubernetes `configMapRef`. Values that are placeholders rather than defaults (`[your-shop].myshopify.com`, `<team>`, `your-account`, `CHANGE_ME`, `xxx`) are skipped, and the reasoning log names each skipped key; set real values in `[ci.env]`.
- **Where the env goes:** the build and test steps (and E2E steps) of each job get the same `env:`, because builds such as `next build` read the same variables as the tests. Deployment credentials (`VERCEL_*`, `FIREBASE_*`, `AWS_*`, `DOCKER_*`) go only to deploy jobs.

## 8. Cloud Deployment Targets (`CloudDetector`)

- **Vercel:** Detects `vercel.json` or `.vercel`, extracts project metadata and serverless `api/` presence, adds `VERCEL_TOKEN`, `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID` secrets, and synthesizes a `deploy_vercel` job using `amondnet/vercel-action@v25` on pushes to `main`.
- **Netlify:** Detects `netlify.toml`, notes functions and edge functions, adds `NETLIFY_AUTH_TOKEN` and `NETLIFY_SITE_ID`, and synthesizes `deploy_netlify`: it sets up the root Node project and runs `npx netlify-cli@27 deploy --build --prod`, the same build Netlify's own Git builds run. If Netlify already builds from Git, set `[ci] include_deploy = false`.
- **Firebase:** Detects `firebase.json` or `.firebaserc`, extracts `projectId` and active features (`hosting`, `functions`, `firestore`, `storage`, `emulators`, `remoteconfig`), adds `FIREBASE_SERVICE_ACCOUNT`, and synthesizes `deploy_firebase` via `FirebaseExtended/action-hosting-deploy@v0`.
