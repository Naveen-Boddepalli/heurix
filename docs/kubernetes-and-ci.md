# Synthesized CI/CD & Kubernetes Manifests

From a single `ProjectContext` Intermediate Representation, Heurix synthesizes three families of configuration files, validating every byte against JSON schemas (`PreflightValidator`) prior to writing to disk.

## 1. GitHub Actions (`.github/workflows/ci.yml`)

- Pins exact runtime setup actions (`actions/setup-python@v7.1.0`, `astral-sh/setup-uv@v10.4.0`, `actions/setup-node@v7`, `pnpm/action-setup@v6`, `oven-sh/setup-bun@v2`, `dtolnay/rust-toolchain@stable`, `actions/setup-go@v7`).
- Enables package manager caching (`cache: 'pnpm'`, `Swatinem/rust-cache@v2`, `enable-cache: true`).
- Injects `services:` containers (`postgres:16-alpine`, `redis:7-alpine`, etc.) with Docker health checks (`pg_isready`, `redis-cli ping`) and ports, only on the jobs that use them. From compose files it takes backing services only, never a service compose builds (see [Docker & Compose](heuristics.md#6-docker--compose-dockerdetector)).
- Runs Node test scripts that invoke Playwright or Cypress in the browser test job. If there is no separate job, the package job runs the suite with its browser setup.
- Quotes values the way the repository's Prettier does: `"3.12"` when it uses Prettier without `singleQuote: true` (a `.prettierrc`, `prettier.config.*`, or a `prettier` key or dependency in `package.json`), otherwise `'3.12'`. A repository whose lint or test step runs `prettier --check .` then accepts the generated workflow, `dependabot.yml` and `k8s/` files. When merging into an existing file, only the lines Heurix writes are requoted.
- Skips example defaults such as `<team>`, `[your-shop].myshopify.com`, `your-account`, `CHANGE_ME` and `xxx`. The reasoning log names each skipped key. Supply real non-sensitive defaults in `[ci.env]` if needed.
- Wires non-sensitive defaults from `.env.example` into the build and test steps' `env:` and sensitive variables into `${{ secrets.KEY }}`.
- Adds `deploy_vercel` or `deploy_firebase` jobs (with `needs: test`) when cloud targets (`vercel.json`, `firebase.json`, `.firebaserc`) are present.
- Hardens every new workflow: `permissions: contents: read`, a `concurrency` group per branch or PR (a new push cancels a superseded pull-request run, never a run on a pushed branch, so deploys aren't cut off), `timeout-minutes` on each job (60, or `[ci].timeout_minutes`), and `persist-credentials: false` on checkout. Existing workflows get these only with `[ci] harden = true` (see [Hardening existing workflows](getting-started.md#hardening-existing-workflows)).
- Writes no CI workflow for a repository with nothing it can build or test, such as a Dockerfile-only repository or one in a language Heurix doesn't support yet, rather than a job that only checks out the code; `hx generate` says so.

## 2. Dependabot (`.github/dependabot.yml`)

Generates weekly update schedules for `github-actions` plus every ecosystem detected in the repository (`pip`, `npm`, `cargo`, `gomod`, `docker`), including sub-directory rules for monorepo packages.

## 3. Kubernetes Manifests (`k8s/`)

When the repository builds a `Dockerfile` and asks for Kubernetes (a `[kubernetes]` section or `[ci] include_k8s = true` in `.heurix.toml`, or `k8s/` manifests an earlier `hx generate` wrote), and `--k8s` is enabled, Heurix synthesizes:

- `k8s/deployment.yaml`: Container image, port inferred from `Dockerfile EXPOSE` or framework defaults (`8000` FastAPI, `3000` Next.js/Express, `8501` Streamlit, `8080` fallback), runtime-appropriate CPU/memory requests (`50m`/`64Mi` for Go/Rust vs. `100m`/`256Mi` for Python/Node), `livenessProbe`, `readinessProbe` (`/_stcore/health` for Streamlit), and `envFrom` (`configMapRef` / `secretRef`).
- `k8s/service.yaml`: `ClusterIP` service targeting the container port.
- `k8s/ingress.yaml`: `networking.k8s.io/v1` Ingress with `ingressClassName: nginx`.
- `k8s/kind-config.yaml`: Local Kubernetes in Docker cluster configuration with port mappings.
- `k8s/configmap.yaml`: Synthesized whenever non-sensitive environment defaults are extracted from `.env.example` / `.env.template`.

- **Security context.** Every container drops all capabilities, can't escalate privileges and gets a read-only root filesystem, with `emptyDir` volumes for `/tmp` (and `/var/cache/nginx` and `/var/run` for nginx images) so the app can still write scratch files. The pod gets `runAsNonRoot: true` and `runAsUser` only when the Dockerfile's final stage runs as a non-root user Heurix can turn into a UID: `USER 10001`, `USER 1000:1000`, the users common images create (`node` is 1000, `nobody` 65534, `nginx` 101), or a distroless or Chainguard `:nonroot` image (65532). The kubelet refuses to start a `runAsNonRoot` pod whose image runs as root, or as a user name it can't check, so an image without such a `USER` gets neither key; add `USER 10001` to the Dockerfile, or set `[kubernetes] run_as_user` when the user is a name. A port below 1024 gets the `net.ipv4.ip_unprivileged_port_start = "0"` sysctl, so a container without `NET_BIND_SERVICE` can still bind it.
- **When manifests aren't generated.** A Dockerfile alone isn't a request for Kubernetes, so a repository with nothing above gets no `k8s/`, and `hx generate` says how to turn it on. One Deployment describes one image, and a repository's own manifests know more than Heurix does. So without a `[kubernetes]` section in `.heurix.toml`, nothing is generated when the repository already has Kubernetes manifests (YAML with `apiVersion` and a workload, Service or Ingress `kind`), a Helm `Chart.yaml` or a `kustomization.yaml` outside test, example and docs directories, or when it builds images from more than one directory (the voting app's `vote/`, `result/` and `worker/`). `hx generate` says why. Heurix's own `k8s/` output doesn't count, so regenerating keeps working.

The app, container, Service and Ingress names come from the repository name in the `origin` remote URL (the checkout folder's name when there is no remote), so every clone generates the same manifests. When the repository has several Dockerfiles, the port comes from the root one first.
