# Contributing to Heurix

Thanks for helping out. Bug reports, fixes, new detectors and doc improvements are all welcome. For anything bigger than a small fix, open an issue first so we can agree on the approach before you spend time on it.

By taking part you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md). Report security issues privately as described in [SECURITY.md](SECURITY.md), not in a public issue.

## Development setup

You need Python 3.10 or newer. For the docs site you also need Node.js (CI uses 24) and pnpm 10.

```bash
git clone https://github.com/Naveen-Boddepalli/heurix.git
cd heurix
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev,build]'
```

`hx` and `heurix` now run your working copy.

## Tests and quality gates

CI runs the same checks as `make qa`, on Python 3.10, 3.11 and 3.12. Run it before you open a pull request:

```bash
make qa
```

That covers:

| Command | What it checks |
|---------|----------------|
| `make lint` | `ruff check .` |
| `ruff format --check .` | Formatting (run `make format` to fix it) |
| `make typecheck` | `mypy` |
| `make cov` | The test suite with branch coverage; fails below 85% |
| `make perf` | Timing benchmarks (marked `perf`), run without coverage tracing |

While you work, `make test` runs the whole suite, and `.venv/bin/pytest tests/test_security.py -k injection` runs part of it.

CI also runs Heurix on its own workflows. Run it locally with:

```bash
make check   # hx check --security
```

### Real-world repositories

`make realworld` runs Heurix against the public repositories pinned in `scripts/realworld/repos.txt`, the way a new user would: `scan`, `check` (including the JSON and SARIF reports), `diff`, then `generate` twice, once merging into the repo's own CI workflow and once with it removed, `check` after each, and [actionlint](https://github.com/rhysd/actionlint) on every generated workflow if it is installed. It flags crashes, failing commands, output that changes on a second `generate`, merges that change the repo's own jobs or triggers, and actionlint errors, then prints a scorecard. The generated workflows aren't run.

```bash
make realworld                                   # all repos; clones are cached in ~/.cache/heurix-realworld
make realworld ARGS="--only hono express"        # repos whose name contains a word
make realworld ARGS="--baseline ~/.cache/heurix-realworld/results/<earlier run>"   # what changed since then
```

Run it before a release and when you change detection or merging. Compare with a run from `main` to see what your change fixed or broke. A scheduled workflow (`realworld.yml`) also runs it every week.

`make realworld` only reads the generated workflows. To see them run, `scripts/realworld/cloud.py` pushes the CI that `hx generate` writes for the repos in `scripts/realworld/cloud.txt` to private scratch repositories on your GitHub account (`hx-e2e-<owner>-<repo>`, one commit each, the upstream's other workflows removed) and lets Actions run it. This creates repositories and uses your Actions minutes, so it asks first; `--dry-run` only stages the commits.

```bash
python scripts/realworld/cloud.py push --dry-run   # stage locally, nothing on GitHub
python scripts/realworld/cloud.py push             # create or force-push the scratch repos
manifest=/path/printed/by/push.json
python scripts/realworld/cloud.py status --manifest "$manifest"
python scripts/realworld/cloud.py collect --manifest "$manifest"
python scripts/realworld/cloud.py archive          # when you're done
```

Each push prints the path to a manifest containing the scratch commit IDs for that batch.
Pass it to both `status --manifest <path>` and `collect --manifest <path>` to keep later retries
out of the comparison. Without that option, both commands use the latest shared state.
The results directory includes a copy of the selected manifest. For workflows that filter
pushes by path and include `.github/workflows/**`, the scratch copy gets a unique YAML
comment so a repeat run changes the workflow file.

### Release comparison

Start from a clean checkout of the candidate with its editable install active. Record
`git rev-parse HEAD` and `hx --version` together. The manifest identifies the scratch
commits and upstream pins, but the version string alone can cover several Heurix revisions.
Run the dry run first. After approval for the GitHub changes and runner minutes, push
the full list once without `--only`. Check that all 12 entries are present before using
that manifest. A partial push can still produce a valid manifest.

Wait for every run to finish, then save `_cloud.md`, `manifest.json` and the per-repository
JSON files with the candidate SHA. Review missing, skipped and failed jobs even when
`collect` exits successfully. Report repository and job totals separately. Keep retries
separate and repeat the full batch after generator changes. For a formatting failure,
run the same check on the untouched upstream pin and on the generated tree. Keep the
upstream check enabled and record any pre-existing failures.

## Docs and the website

Guides live in `docs/`, and the site (docs reader and in-browser playground) is in `site/`:

```bash
pnpm --dir site install
make site-dev     # dev server on http://localhost:5173
make site-build   # syncs docs and llms.txt, type-checks and builds site/dist
```

The playground runs a TypeScript port of the heuristics in `site/src/engine/`. If you change what Heurix generates, check whether the playground needs the same change.

## Pull requests

- Keep each pull request to one change, and add or update tests for it. A bug fix should come with a test that fails without it.
- Add a line under `## Unreleased` in [CHANGELOG.md](CHANGELOG.md) for anything a user would notice.
- Update the relevant page in `docs/` when you change a command, flag or `.heurix.toml` key.
- Generated output must stay deterministic: the same repository has to produce the same files every time, with no network calls (`hx pin` is the one exception).
- Commit messages follow the existing style: `feat(check): ...`, `fix(merger): ...`, `docs: ...`, `test: ...`, `ci: ...`.

## Adding a detector

Detectors live in `src/heurix/detectors/`. Each one subclasses `BaseDetector` (`base.py`): `detect()` is a quick check against the shared `RepoIndexer`, and `analyze()` records what it found in the `ProjectContext` (`src/heurix/core/context.py`). Register a new detector in `ALL_DETECTORS` in `detectors/__init__.py`. Synthesizers in `src/heurix/synthesizers/` turn that context into YAML. [docs/architecture.md](docs/architecture.md) describes the layers, and [docs/heuristics.md](docs/heuristics.md) lists what each detector reads, so add your detector's signals there too.
