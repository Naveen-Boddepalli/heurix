"""Vitest's browser mode launches Playwright browsers, so the unit-test job has to install them."""

import json
from pathlib import Path

import pytest
from ruamel.yaml import YAML

from heurix.detectors import analyze_repository
from heurix.synthesizers.github_actions import GitHubActionsSynthesizer

INSTALL = "Install Playwright browsers"
# Modelled on vuejs/core: browser mode is one of several projects.
CONFIG = """import { playwright } from '@vitest/browser-playwright'
export default defineConfig({
  test: {
    projects: [
      { test: { name: 'unit' } },
      { test: { name: 'e2e-browser', browser: {
        instances: [{ browser: 'chromium' }], provider: playwright(), enabled: true } } },
    ],
  },
})
"""
OLD_CONFIG = "export default { test: { browser: { enabled: true, provider: 'playwright', name: 'firefox' } } }"
OFF = CONFIG.replace("enabled: true", "enabled: false")


def _steps(
    root: Path, config: str, test: str = "vitest", scripts: dict[str, str] | None = None, split_e2e: bool | None = None
) -> dict[str, list[dict[str, str]]]:
    package = {
        "name": "demo",
        "packageManager": "pnpm@10.0.0",
        "scripts": {"test": test, **(scripts or {})},
        "devDependencies": {"vitest": "4", "playwright": "1", "@vitest/browser-playwright": "4"},
    }
    (root / "package.json").write_text(json.dumps(package), encoding="utf-8")
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (root / "vitest.config.ts").write_text(config, encoding="utf-8")
    context = analyze_repository(root)
    context.split_e2e_jobs = split_e2e
    files = GitHubActionsSynthesizer().synthesize(context)
    jobs = YAML(typ="safe").load(files[".github/workflows/ci.yml"])["jobs"]
    return {name: job.get("steps", []) for name, job in jobs.items()}


def _installs(steps: dict[str, list[dict[str, str]]]) -> list[str]:
    return [step["run"] for job in steps.values() for step in job if step.get("name") == INSTALL]


@pytest.mark.parametrize(
    ("config", "test", "browsers"),
    [
        (CONFIG, "vitest", " chromium"),
        (OLD_CONFIG, "vitest run", " firefox"),
        (OFF, "vitest --browser", " chromium"),
        (OFF, "vitest --browser=webkit", " chromium webkit"),
        ("export default { test: { browser: { enabled: true, provider: playwright() } } }", "vitest", ""),
    ],
)
def test_browsers_are_installed_before_the_tests(tmp_path: Path, config: str, test: str, browsers: str) -> None:
    steps = _steps(tmp_path, config, test)
    assert _installs(steps) == [f"pnpm exec playwright install --with-deps{browsers}"]
    names = next([s.get("name") for s in job] for job in steps.values() if any(s.get("name") == INSTALL for s in job))
    assert names.index(INSTALL) + 1 == names.index("Run tests (node)")


@pytest.mark.parametrize(
    ("config", "test"),
    [
        (OFF, "vitest"),
        (OFF, "vitest --browser=false"),
        (CONFIG.replace("enabled: true", "// enabled: true\n"), "vitest"),
        (CONFIG.replace("provider: playwright()", "provider: webdriverio()"), "vitest"),
        (CONFIG, "jest"),
        ("export default {}", "vitest"),
    ],
)
def test_no_browsers_when_the_unit_tests_launch_none(tmp_path: Path, config: str, test: str) -> None:
    assert _installs(_steps(tmp_path, config, test)) == []


def test_one_install_when_the_e2e_suite_shares_the_job(tmp_path: Path) -> None:
    (tmp_path / "playwright.config.ts").write_text("export default { use: { browserName: 'webkit' } }")
    steps = _steps(tmp_path, CONFIG, scripts={"test:e2e": "playwright test"}, split_e2e=False)
    assert _installs(steps) == ["pnpm exec playwright install --with-deps chromium webkit"]
    names = [s.get("name") for job in steps.values() for s in job]
    assert names.index(INSTALL) < names.index("Run tests (node)") < names.index("Run E2E tests (playwright)")
