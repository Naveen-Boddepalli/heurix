"""
Compose services and env copied into CI (A10, A11 in the 0.6.0 real-repo run).

The FastAPI full-stack template got traefik, adminer and its own `backend:latest` image as
service containers on every job (a runner can't pull `backend:latest`, so every job failed at
"Initialize containers"), with `${POSTGRES_PASSWORD:?Variable not set}` copied literally.
Vercel Commerce ran `next build` without the env its tests got from `.env.example`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from heurix.cli import app
from heurix.core.context import ProjectContext
from heurix.core.indexer import RepoIndexer
from heurix.detectors import analyze_repository
from heurix.detectors.docker_detector import DockerDetector
from heurix.detectors.service_reconciler import is_backing_service_image, resolve_compose_value
from heurix.synthesizers.github_actions import GitHubActionsSynthesizer

TEST_FILE = "def test_ok():\n    assert True\n"


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _render(root: Path) -> str:
    return GitHubActionsSynthesizer().synthesize(analyze_repository(root))[".github/workflows/ci.yml"]


def _ci(root: Path) -> dict[str, Any]:
    return YAML(typ="safe").load(_render(root))


def _compose_services(root: Path) -> ProjectContext:
    context = ProjectContext(repo_name="demo", repo_root=str(root))
    DockerDetector().analyze(RepoIndexer(root), context)
    return context


def _job_for(ci: dict[str, Any], working_dir: str) -> dict[str, Any]:
    for job in ci["jobs"].values():
        wd = ((job.get("defaults") or {}).get("run") or {}).get("working-directory", ".")
        if wd == working_dir:
            return job
    raise AssertionError(f"no job for {working_dir}: {list(ci['jobs'])}")


def _service_images(job: dict[str, Any]) -> list[str]:
    return sorted(svc["image"] for svc in (job.get("services") or {}).values())


# --- interpolation ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "resolved"),
    [
        ("plain", "plain"),
        ("  padded  ", "padded"),
        ("${A:-fallback}", "fallback"),
        ("${A-fallback}", "fallback"),
        ("${A:-}", ""),
        ("${A:-${B:-nested}}", "nested"),
        ("${A:+alt}", ""),
        ("${A+alt}", ""),
        ("postgres:${PG_VERSION:-16}-alpine", "postgres:16-alpine"),
        ("http://${API_HOST:-localhost}:8080/api", "http://localhost:8080/api"),
        ("pa$$word", "pa$word"),
        ("cost: 5$", "cost: 5$"),
        ("${A}", None),
        ("$A", None),
        ("${A:?Variable not set}", None),
        ("${A?required}", None),
        ("postgresql://postgres:${POSTGRES_PASSWORD:?Variable not set}@db:5432/app", None),
        ("prefix-$NAME", None),
        ("${A:-${B}}", None),
        ("${unclosed", None),
        ("${}", None),
    ],
)
def test_resolve_compose_value(raw: str, resolved: str | None):
    assert resolve_compose_value(raw) == resolved


@pytest.mark.parametrize(
    ("image", "backing"),
    [
        ("postgres:18", True),
        ("mysql:8.4", True),
        ("mariadb:11", True),
        ("redis:alpine", True),
        ("rabbitmq:4-management", True),
        ("docker.elastic.co/elasticsearch/elasticsearch:8.15.0", True),
        ("quay.io/minio/minio", True),
        ("confluentinc/cp-kafka:7.6.0", True),
        ("mcr.microsoft.com/mssql/server:2022-latest", True),
        ("traefik:v3.7", False),
        ("adminer", False),
        ("nginx:alpine", False),
        ("axllent/mailpit", False),
        ("backend:latest", False),
        ("node:22", False),
    ],
)
def test_backing_service_images(image: str, backing: bool):
    assert is_backing_service_image(image) is backing


# --- which compose services become CI services ---------------------------------------------------

FASTAPI_COMPOSE = """\
services:
  proxy:
    image: traefik:v3.7
  db:
    image: postgres:18
    environment:
      - POSTGRES_PASSWORD=${POSTGRES_PASSWORD:?Variable not set}
      - POSTGRES_DB=app
  adminer:
    image: adminer
    depends_on: [db]
  backend:
    image: backend:latest
    depends_on:
      db:
        condition: service_healthy
    environment:
      PROJECT_NAME: ${PROJECT_NAME:?Variable not set}
      DATABASE_URL: postgresql://postgres:${POSTGRES_PASSWORD:?Variable not set}@db:5432/app
    build:
      context: .
      dockerfile: backend/Dockerfile
"""


def test_only_backing_services_are_promoted(tmp_path: Path):
    context = _compose_services(_write(tmp_path, {"compose.yml": FASTAPI_COMPOSE}))
    assert [s.name for s in context.services] == ["db"]
    db = context.services[0]
    assert db.image == "postgres:18"
    # `:?` means "required"; nothing sets it on a runner, so the key is dropped (and the
    # reconciler fills in a password the image accepts).
    assert db.env == {"POSTGRES_DB": "app"}
    assert db.consumer_dirs == [["backend", "."]]
    log = "\n".join(context.explain_log)
    assert "Skipping 'backend' from compose.yml: compose builds it" in log
    assert "Skipping 'proxy' (traefik:v3.7)" in log
    assert "Skipping 'adminer' (adminer)" in log


def test_image_and_ports_are_interpolated(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "docker-compose.yml": """\
services:
  db:
    image: postgres:${PG_VERSION:-16}
    ports:
      - "${DB_PORT:-5433}:5432"
  cache:
    image: ${REDIS_IMAGE}
  search:
    image: opensearchproject/opensearch:${OS_TAG:?set it}
""",
        },
    )
    context = _compose_services(root)
    assert [(s.name, s.image, s.ports) for s in context.services] == [("db", "postgres:16", [5432])]
    log = "\n".join(context.explain_log)
    assert "its image '${REDIS_IMAGE}' needs variables CI doesn't set" in log


def test_fastapi_template_shape(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "compose.yml": FASTAPI_COMPOSE,
            "backend/pyproject.toml": '[project]\nname = "app"\ndependencies = ["psycopg[binary]", "pytest"]\n',
            "backend/uv.lock": "",
            "backend/tests/test_app.py": TEST_FILE,
            "backend/Dockerfile": "FROM python:3.12\n",
            "frontend/package.json": '{"name": "frontend", "scripts": {"build": "vite build"}}\n',
            "frontend/package-lock.json": "{}\n",
        },
    )
    rendered = _render(root)
    assert "${" not in rendered.replace("${{", "")
    for absent in ("traefik", "adminer", "backend:latest"):
        assert absent not in rendered
    ci = YAML(typ="safe").load(rendered)
    backend = _job_for(ci, "backend")
    assert _service_images(backend) == ["postgres:18"]
    pg = next(iter(backend["services"].values()))
    assert pg["env"]["POSTGRES_DB"] == "app"
    assert pg["env"]["POSTGRES_PASSWORD"]
    assert not _job_for(ci, "frontend").get("services")


def test_services_go_to_the_jobs_whose_compose_services_use_them(tmp_path: Path):
    # The voting app: vote (Python) uses redis, result (Node) uses postgres, and worker (.NET,
    # no job) uses both. Before, every job got every service.
    root = _write(
        tmp_path,
        {
            "docker-compose.yml": """\
services:
  vote:
    build: ./vote
    depends_on:
      redis:
        condition: service_healthy
  result:
    build: ./result
    depends_on:
      db:
        condition: service_healthy
  worker:
    build:
      context: ./worker
    depends_on: [redis, db, cache]
  redis:
    image: redis:alpine
  db:
    image: postgres:15-alpine
  cache:
    image: memcached:1.6
""",
            "vote/requirements.txt": "flask\n",
            "vote/tests/test_app.py": TEST_FILE,
            "result/package.json": '{"name": "result", "scripts": {"test": "node --test"}}\n',
            "result/package-lock.json": "{}\n",
            "worker/Program.cs": "class Program {}\n",
        },
    )
    ci = _ci(root)
    assert _service_images(_job_for(ci, "vote")) == ["redis:alpine"]
    assert _service_images(_job_for(ci, "result")) == ["postgres:15-alpine"]
    # Only the worker uses memcached, and the worker has no job.
    assert "memcached" not in _render(root)


def test_links_count_as_dependencies(tmp_path: Path):
    # bakerydemo links its app to db and redis instead of using depends_on alone.
    root = _write(
        tmp_path,
        {
            "docker-compose.yml": """\
services:
  db:
    image: postgres:18.1
  app:
    build:
      context: .
      dockerfile: ./Dockerfile
    links:
      - db:db
""",
        },
    )
    context = _compose_services(root)
    assert context.services[0].consumer_dirs == [["."]]


def test_compose_services_without_dependents_go_to_every_job(tmp_path: Path):
    # A compose file that only runs the database for local development says nothing about
    # which code uses it, so it stays on every job, as before.
    root = _write(
        tmp_path,
        {
            "docker-compose.yml": "services:\n  db:\n    image: postgres:16\n",
            "api/requirements.txt": "flask\n",
            "api/tests/test_api.py": TEST_FILE,
            "web/package.json": '{"name": "web", "scripts": {"test": "node --test"}}\n',
            "web/package-lock.json": "{}\n",
        },
    )
    ci = _ci(root)
    assert _service_images(_job_for(ci, "api")) == ["postgres:16"]
    assert _service_images(_job_for(ci, "web")) == ["postgres:16"]


def test_mysql_gets_a_root_password_when_compose_needs_one_from_the_shell(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "docker-compose.yml": """\
services:
  mysql:
    image: mysql:8.4
    environment:
      MYSQL_ROOT_PASSWORD: ${MYSQL_ROOT_PASSWORD:?required}
      MYSQL_DATABASE: app
""",
            "requirements.txt": "flask\n",
            "tests/test_app.py": TEST_FILE,
        },
    )
    svc = _ci(root)["jobs"]["test"]["services"]["mysql"]
    assert svc["image"] == "mysql:8.4"
    assert sorted(svc["env"]) == ["MYSQL_DATABASE", "MYSQL_ROOT_PASSWORD"]
    assert svc["env"]["MYSQL_DATABASE"] == "app"
    assert svc["env"]["MYSQL_ROOT_PASSWORD"] and "${" not in svc["env"]["MYSQL_ROOT_PASSWORD"]
    assert svc["ports"] == ["3306:3306"]


def test_regenerate_drops_services_earlier_versions_copied(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "compose.yml": FASTAPI_COMPOSE,
            "requirements.txt": "flask\n",
            "tests/test_app.py": TEST_FILE,
        },
    )

    def generate() -> tuple[str, str]:
        res = CliRunner().invoke(app, ["generate", "--path", str(root), "--yes", "--no-explain", "--no-k8s"])
        assert res.exit_code == 0, res.stdout
        return (root / ".github/workflows/ci.yml").read_text(encoding="utf-8"), res.stdout

    current, _ = generate()
    # What 0.6.0 generated for the same job: the proxy and the app's own image as services.
    old = current.replace(
        "    services:\n",
        "    services:\n"
        "      proxy:\n"
        "        image: traefik:v3.7\n"
        "      backend:\n"
        "        image: backend:latest\n"
        "        env:\n"
        "          PROJECT_NAME: ${PROJECT_NAME:?Variable not set}\n",
        1,
    )
    assert old != current
    (root / ".github/workflows/ci.yml").write_text(old, encoding="utf-8")

    regenerated, out = generate()
    assert regenerated == current
    assert "jobs.test.services" in out


# --- A11: env on the build step ------------------------------------------------------------------


def test_build_step_gets_the_test_env(tmp_path: Path):
    # Vercel Commerce: `next build` ran before the test step, without SHOPIFY_*.
    root = _write(
        tmp_path,
        {
            "package.json": '{"name": "commerce", "scripts": {"build": "next build", "test": "vitest run"}}\n',
            "package-lock.json": "{}\n",
            ".env.example": (
                'COMPANY_NAME="Vercel Inc."\n'
                'SHOPIFY_STORE_DOMAIN="[your-shopify-store-subdomain].myshopify.com"\n'
                'SHOPIFY_STOREFRONT_ACCESS_TOKEN=""\n'
                'VERCEL_TOKEN=""\n'
            ),
        },
    )
    steps = _ci(root)["jobs"]["test"]["steps"]
    build = next(s for s in steps if s.get("name") == "Build (node)")
    test = next(s for s in steps if s.get("name") == "Run tests (node)")
    assert build["env"] == test["env"]
    assert build["env"]["COMPANY_NAME"] == "Vercel Inc."
    assert "SHOPIFY_STORE_DOMAIN" not in build["env"]
    assert build["env"]["SHOPIFY_STOREFRONT_ACCESS_TOKEN"] == "${{ secrets.SHOPIFY_STOREFRONT_ACCESS_TOKEN }}"
    # Deployment credentials stay out of build and test steps.
    assert "VERCEL_TOKEN" not in build["env"]


def test_build_step_without_env_has_no_env_key(tmp_path: Path):
    root = _write(
        tmp_path,
        {
            "package.json": '{"name": "lib", "scripts": {"build": "tsc", "test": "node --test"}}\n',
            "package-lock.json": "{}\n",
        },
    )
    build = next(s for s in _ci(root)["jobs"]["test"]["steps"] if s.get("name") == "Build (node)")
    assert "env" not in build
