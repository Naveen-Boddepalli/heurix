"""Bugs found on 2026-12-30 by running Heurix on 40 repositories it had not seen before."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from cli_runner import CliRunner
from heurix.cli import app

runner = CliRunner()
KARMA = "@angular-devkit/build-angular:karma"


def _write(root: Path, files: dict[str, Any]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


def _generate(root: Path) -> dict[str, Any]:
    result = runner.invoke(app, ["generate", "--path", str(root), "--yes"])
    assert result.exit_code == 0, result.stdout
    check = runner.invoke(app, ["check", "--path", str(root)])
    assert check.exit_code == 0, check.stdout
    jobs = YAML(typ="safe").load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def _runs(jobs: dict[str, Any]) -> list[str]:
    return [step["run"] for job in jobs.values() for step in job["steps"] if "run" in step]


def _angular(script: str = "ng test", builder: str = KARMA, launcher: bool = True) -> dict[str, Any]:
    dev = {"@angular/cli": "^19.0.0", "karma": "~6.4.0"}
    if launcher:
        dev["karma-chrome-launcher"] = "~3.2.0"
    return {
        "package.json": {"name": "web", "scripts": {"test": script}, "devDependencies": dev},
        "package-lock.json": {"name": "web", "lockfileVersion": 3},
        "angular.json": {"projects": {"web": {"architect": {"test": {"builder": builder}}}}},
    }


@pytest.mark.parametrize(
    ("files", "command"),
    [
        (_angular(), "npm test -- --watch=false --browsers=ChromeHeadless"),
        (_angular(builder="@angular/build:karma"), "npm test -- --watch=false --browsers=ChromeHeadless"),
        (_angular("ng test --no-watch"), "npm test -- --browsers=ChromeHeadless"),
        (_angular("ng test --watch=false --browsers=ChromeHeadless"), "npm test"),
        (_angular(launcher=False), "npm test -- --watch=false"),
        # Its own launcher may carry flags the tests need, such as --no-sandbox.
        (
            {**_angular(), "karma.conf.js": "module.exports = c => c.set({customLaunchers: {CI: {}}})"},
            "npm test -- --watch=false",
        ),
        # The Vitest builder stops by itself, and flags can't be passed through a compound script.
        (_angular(builder="@angular/build:unit-test"), "npm test"),
        (_angular("ng test && echo done"), "npm test"),
    ],
)
def test_karma_runs_once_in_headless_chrome(tmp_path: Path, files: dict[str, Any], command: str) -> None:
    _write(tmp_path, files)
    assert [run for run in _runs(_generate(tmp_path)) if run.startswith("npm test")] == [command]


def test_karma_flags_need_no_separator_with_pnpm(tmp_path: Path) -> None:
    files = _angular()
    del files["package-lock.json"]
    _write(tmp_path, {**files, "pnpm-lock.yaml": "lockfileVersion: '9.0'\n"})
    assert "pnpm test --watch=false --browsers=ChromeHeadless" in _runs(_generate(tmp_path))


def test_setup_py_uses_the_test_extra_from_setup_cfg(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "setup.py": "from setuptools import setup\nsetup()\n",
            "setup.cfg": "[metadata]\nname = demo\n[options.extras_require]\ntest =\n    pytest\n    responses\n",
            "tests/test_a.py": "import pytest\n\n\ndef test_a():\n    pass\n",
        },
    )
    assert "pip install -e '.[test]'" in _runs(_generate(tmp_path))


def test_setup_py_without_setup_cfg_metadata_is_unchanged(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "setup.py": "from setuptools import setup\nsetup(name='demo')\n",
            "setup.cfg": "[flake8]\nmax-line-length = 100\n",
            "tests/test_a.py": "import pytest\n\n\ndef test_a():\n    pass\n",
        },
    )
    assert "pip install -e . pytest" in _runs(_generate(tmp_path))


@pytest.mark.parametrize(
    ("source", "has_e2e"),
    [
        ("import { chromium } from '@playwright/test';\nlet b: import('@playwright/test').Browser;\n", False),
        ("import type { Page } from '@playwright/test';\nimport { chromium } from '@playwright/test';\n", False),
        ("import { chromium } from '@playwright/test';\n// import { test } from '@playwright/test'\n", False),
        ("import { test, expect } from '@playwright/test';\n", True),
        ("import { chromium, test as base } from '@playwright/test';\n", True),
        ("import * as pw from '@playwright/test';\n", True),
        ("const { test } = require('@playwright/test');\n", True),
        ("export {};\n", True),  # nothing shows how the package is used
    ],
)
def test_playwright_used_only_to_launch_browsers_has_no_e2e_job(tmp_path: Path, source: str, has_e2e: bool) -> None:
    pkg = {"name": "x", "scripts": {"test": "vitest run"}, "devDependencies": {"@playwright/test": "1", "vitest": "1"}}
    _write(tmp_path, {"package.json": pkg, "package-lock.json": {"lockfileVersion": 3}, "tests/browser.ts": source})
    assert any("playwright test" in run for run in _runs(_generate(tmp_path))) is has_e2e


def test_new_workflow_warns_about_actions_missing_from_the_lockfile(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "go.mod": "module example.com/x\n\ngo 1.23\n",
            "main.go": "package main\n\nfunc main() {}\n",
            ".github/workflows/actions.lock": "version: 'v0.0.3'\nworkflows:\n  .github/workflows/ci.yml: []\n",
        },
    )
    result = runner.invoke(app, ["generate", "--path", str(tmp_path), "--yes"])
    assert result.exit_code == 0, result.stdout
    assert "gh actions-lock" in result.stdout
    assert "actions/checkout@" in result.stdout
