"""Recognize a FastAPI backend serving Vite assets and a Compose Playwright service."""

from __future__ import annotations

import re
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from heurix.core.context import ProjectContext
from heurix.core.indexer import RepoIndexer


def _services(indexer: RepoIndexer, path: str) -> dict[str, Any]:
    try:
        doc = YAML(typ="safe").load(indexer.read_text(path) or "")
    except (YAMLError, RecursionError, ValueError):
        return {}
    services = doc.get("services") if isinstance(doc, dict) else None
    return services if isinstance(services, dict) else {}


def detect_fullstack(indexer: RepoIndexer, context: ProjectContext) -> None:
    packages = {p.path: p for p in context.monorepo_packages if not p.in_root_job}
    frontend, backend = packages.get("frontend"), packages.get("backend")
    if not frontend or not backend or frontend.package_manager != "bun" or backend.package_manager != "uv":
        return

    # The backend imports the built UI at startup. A different job's checkout cannot supply it.
    vite = indexer.read_text("frontend/vite.config.ts") or indexer.read_text("frontend/vite.config.js") or ""
    main = indexer.read_text("backend/app/main.py") or ""
    if (
        frontend.build_cmd == "bun run build"
        and backend.test_cmd
        and re.search(r"""^\s*outDir\s*:\s*["']\.\./backend/app/frontend/?["']""", vite, re.M)
        and "app.frontend(" in main
        and re.search(r"""Path\(__file__\)\.parent\s*/\s*["']frontend["']""", main)
    ):
        context.build_frontend_for_backend = True
        context.add_explain(
            "Vite builds backend/app/frontend, so the Python job builds the UI before importing the app."
        )

    if not indexer.has_file("backend/scripts/prestart.sh"):
        return
    services = _services(indexer, "compose.yml")
    api = services.get("backend")
    if not isinstance(api, dict) or "db" not in services or "build" not in api:
        return
    context.backend_prestart = context.build_frontend_for_backend and (backend.test_cmd or "").startswith("uv run ")
    if context.backend_prestart:
        context.add_explain("Initialize the backend database with scripts/prestart.sh before pytest.")
    override = _services(indexer, "compose.override.yml")
    browser = override.get("playwright")
    if not isinstance(browser, dict) or "build" not in browser:
        return
    deps = browser.get("depends_on")
    env = browser.get("environment")
    has_base_url = (isinstance(env, dict) and "PLAYWRIGHT_BASE_URL" in env) or (
        isinstance(env, list) and any(isinstance(item, str) and item.startswith("PLAYWRIGHT_BASE_URL=") for item in env)
    )
    if (
        frontend.e2e_test_runner == "playwright"
        and frontend.e2e_cmd == "bun run test"
        and isinstance(deps, (list, dict))
        and "backend" in deps
        and "mailpit" in deps
        and "mailpit" in override
        and has_base_url
        and "healthcheck" in api
        and indexer.has_file("frontend/Dockerfile.playwright")
    ):
        context.compose_playwright = True
        context.add_explain("The Playwright service depends on the backend and mailpit. CI starts them with Compose.")
