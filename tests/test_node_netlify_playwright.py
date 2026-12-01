"""
Node version sources and default, Netlify deploy targets, Playwright browser selection,
trigger branches, include_deploy, and comment blocks kept across smart merges.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from heurix.core.merger import SmartMerger
from heurix.detectors import analyze_repository
from heurix.detectors.node_detector import DEFAULT_NODE_VERSION
from heurix.synthesizers.github_actions import GitHubActionsSynthesizer


def _node_repo(tmp_path: Path, scripts: dict[str, str] | None = None, **files: str) -> Path:
    pkg = {
        "name": "app",
        "scripts": scripts or {"test": "vitest run", "build": "vite build"},
        "devDependencies": {"vite": "8", "vitest": "4"},
    }
    (tmp_path / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    for name, content in files.items():
        path = tmp_path / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return tmp_path


def _ci(tmp_path: Path, policy: str | None = None) -> dict:
    if policy is not None:
        (tmp_path / ".heurix.toml").write_text(policy, encoding="utf-8")
    context = analyze_repository(tmp_path)
    rendered = GitHubActionsSynthesizer().synthesize(context)[".github/workflows/ci.yml"]
    return YAML(typ="safe").load(rendered)


def _node(tmp_path: Path):
    node = analyze_repository(tmp_path).get_language("node")
    assert node is not None
    return node


# --- Node version ---------------------------------------------------------------------------


def test_default_node_version_is_a_supported_lts(tmp_path: Path):
    node = _node(_node_repo(tmp_path))
    assert DEFAULT_NODE_VERSION == "24.x"
    assert (node.runtime_version, node.version_source) == ("24.x", "default")


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("nodejs 22.11.0\npython 3.12\n", "22.11.0"),
        ("python 3.12\nnode 22  # mise alias\n", "22.x"),
    ],
)
def test_node_version_from_tool_versions(tmp_path: Path, content: str, expected: str):
    node = _node(_node_repo(tmp_path, **{".tool-versions": content}))
    assert (node.runtime_version, node.version_source) == (expected, ".tool-versions")


def test_nvmrc_wins_over_tool_versions(tmp_path: Path):
    node = _node(_node_repo(tmp_path, **{".nvmrc": "v20.11.0\n", ".tool-versions": "nodejs 22.1.0\n"}))
    assert (node.runtime_version, node.version_source) == ("20.11.0", ".nvmrc")


def test_unparseable_nvmrc_falls_through_to_next_source(tmp_path: Path):
    node = _node(_node_repo(tmp_path, **{".nvmrc": "lts/*\n", ".node-version": "22\n"}))
    assert (node.runtime_version, node.version_source) == ("22.x", ".node-version")


def test_node_version_from_netlify_toml(tmp_path: Path):
    netlify = '[build]\ncommand = "npm run build"\npublish = "dist"\n\n[build.environment]\nNODE_VERSION = "24"\n'
    node = _node(_node_repo(tmp_path, **{"netlify.toml": netlify}))
    assert (node.runtime_version, node.version_source) == ("24.x", "netlify.toml")


def test_engines_win_over_netlify_toml(tmp_path: Path):
    repo = _node_repo(tmp_path, **{"netlify.toml": '[build.environment]\nNODE_VERSION = "24"\n'})
    pkg = json.loads((repo / "package.json").read_text(encoding="utf-8"))
    pkg["engines"] = {"node": ">=22"}
    (repo / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    node = _node(repo)
    assert (node.runtime_version, node.version_source) == ("22.x", "package.json (engines)")


def test_netlify_node_version_ignored_for_other_base_dir(tmp_path: Path):
    netlify = '[build]\nbase = "site"\n\n[build.environment]\nNODE_VERSION = "22"\n'
    node = _node(_node_repo(tmp_path, **{"netlify.toml": netlify}))
    assert node.version_source == "default"


# --- Netlify ----------------------------------------------------------------------------------


def test_netlify_target_detected_with_features_and_secrets(tmp_path: Path):
    repo = _node_repo(tmp_path, **{"netlify.toml": '[build]\ncommand = "npm run build"\npublish = "dist"\n'})
    (repo / "netlify" / "functions").mkdir(parents=True)
    (repo / "netlify" / "functions" / "hello.mjs").write_text("export default () => {}", encoding="utf-8")
    context = analyze_repository(repo)

    (target,) = context.deployment_targets
    assert target.platform == "netlify"
    assert target.config_file == "netlify.toml"
    assert target.features == ["hosting", "functions"]
    assert target.required_secrets == ["NETLIFY_AUTH_TOKEN", "NETLIFY_SITE_ID"]
    assert {"NETLIFY_AUTH_TOKEN", "NETLIFY_SITE_ID"} <= set(context.required_secrets)


def test_invalid_netlify_toml_warns_and_still_deploys(tmp_path: Path):
    context = analyze_repository(_node_repo(tmp_path, **{"netlify.toml": "[build\n"}))
    assert [t.platform for t in context.deployment_targets] == ["netlify"]
    assert any("netlify.toml" in w for w in context.warnings)


def test_netlify_deploy_job_builds_and_deploys_after_tests(tmp_path: Path):
    doc = _ci(_node_repo(tmp_path, **{"netlify.toml": '[build]\ncommand = "npm run build"\npublish = "dist"\n'}))
    job = doc["jobs"]["deploy_netlify"]

    assert job["needs"] == "test"
    assert job["if"] == "github.ref == 'refs/heads/main' && github.event_name == 'push'"
    names = [s.get("name") for s in job["steps"]]
    assert names[:3] == ["Checkout repository", "Set up Node.js 24.x", "Install dependencies"]
    deploy = job["steps"][-1]
    assert deploy["run"] == "npx --yes netlify-cli@27 deploy --build --prod"
    assert deploy["env"] == {
        "NETLIFY_AUTH_TOKEN": "${{ secrets.NETLIFY_AUTH_TOKEN }}",
        "NETLIFY_SITE_ID": "${{ secrets.NETLIFY_SITE_ID }}",
    }
    assert job["steps"][0]["with"]["persist-credentials"] is False


def test_static_netlify_site_without_package_json_only_checks_out(tmp_path: Path):
    (tmp_path / "netlify.toml").write_text('[build]\npublish = "public"\n', encoding="utf-8")
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    context = analyze_repository(tmp_path)
    rendered = GitHubActionsSynthesizer().synthesize(context)[".github/workflows/ci.yml"]
    steps = YAML(typ="safe").load(rendered)["jobs"]["deploy_netlify"]["steps"]
    assert [s.get("name") for s in steps] == ["Checkout repository", "Deploy to Netlify (Production)"]


def test_include_deploy_false_skips_deploy_jobs(tmp_path: Path):
    repo = _node_repo(tmp_path, **{"netlify.toml": "[build]\n", "vercel.json": "{}"})
    doc = _ci(repo, "[ci]\ninclude_deploy = false\n")
    assert not [job for job in doc["jobs"] if job.startswith("deploy_")]


# --- Trigger branches -------------------------------------------------------------------------


def test_branches_default_to_main_and_master(tmp_path: Path):
    doc = _ci(_node_repo(tmp_path))
    assert doc["on"]["push"]["branches"] == ["main", "master"]


def test_explicit_default_branch_is_the_only_trigger_branch(tmp_path: Path):
    doc = _ci(_node_repo(tmp_path), '[ci]\ndefault_branch = "main"\n')
    assert doc["on"]["push"]["branches"] == ["main"]
    assert doc["on"]["pull_request"]["branches"] == ["main"]


# --- Playwright browsers ----------------------------------------------------------------------


def _pw_install(tmp_path: Path, scripts: dict[str, str], **files: str) -> str:
    repo = _node_repo(tmp_path, scripts, **files)
    pkg = json.loads((repo / "package.json").read_text(encoding="utf-8"))
    pkg["devDependencies"]["playwright"] = "1"
    (repo / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
    doc = _ci(repo)
    job = doc["jobs"].get("test-e2e") or doc["jobs"]["test"]
    (step,) = [s for s in job["steps"] if s.get("name") == "Install Playwright browsers"]
    return step["run"]


def test_playwright_script_with_branded_chrome_installs_only_chrome(tmp_path: Path):
    script = "const ctx = await chromium.launchPersistentContext(dir, { channel: 'chrome', headless: true })\n"
    cmd = _pw_install(
        tmp_path,
        {"test": "vitest run", "test:e2e": "npm run build && node e2e/offline.mjs"},
        **{"e2e__offline.mjs": script},
    )
    assert cmd == "npx playwright install --with-deps chrome"


def test_playwright_config_projects_select_browsers(tmp_path: Path):
    config = """
export default defineConfig({
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    { name: 'mobile', use: { ...devices['iPhone 15'] } },
  ],
})
"""
    cmd = _pw_install(
        tmp_path, {"test": "vitest run", "test:e2e": "playwright test"}, **{"playwright.config.ts": config}
    )
    assert cmd == "npx playwright install --with-deps chromium webkit"


def test_playwright_without_named_browsers_installs_all(tmp_path: Path):
    cmd = _pw_install(tmp_path, {"test": "vitest run", "test:e2e": "playwright test"})
    assert cmd == "npx playwright install --with-deps"


# --- Smart merge comments ---------------------------------------------------------------------

_NEW_CI = """name: CI
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Install dependencies
        run: npm ci
      - name: Run tests (node)
        run: npm test
"""

_EXISTING_CI = """name: CI
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v7
      - name: Install dependencies
        run: npm ci
      # @heurix:preserve
      # Explains the custom step,
      # over two lines.
      - name: Custom step
        run: echo hi
      # Explains the generated test step.
      - name: Run tests (node)
        run: npm test
  # @heurix:preserve
  # Explains the custom job.
  custom:
    # Inside the custom job.
    runs-on: ubuntu-latest
    steps:
      - run: echo custom
"""


def test_comment_blocks_above_steps_and_jobs_survive_merges():
    first = SmartMerger().merge_yaml(_EXISTING_CI, _NEW_CI)
    second = SmartMerger().merge_yaml(first, _NEW_CI)

    for text in (
        "      # @heurix:preserve\n      # Explains the custom step,\n      # over two lines.\n      - name: Custom step",
        "      # Explains the generated test step.\n      - name: Run tests (node)",
        "  # @heurix:preserve\n  # Explains the custom job.\n  custom:\n    # Inside the custom job.",
    ):
        assert text in first
    assert first == second
    for line in ("# Explains the custom step,", "# Explains the custom job.", "# Inside the custom job."):
        assert first.count(line) == 1
