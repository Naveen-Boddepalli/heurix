"""The plain-Python templates must match templates/*.j2, and Jinja2 must stay optional."""

from __future__ import annotations

import random
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from heurix.synthesizers import templating
from heurix.synthesizers.builtin_templates import BUILTIN_TEMPLATES, render_builtin
from heurix.synthesizers.custom_templates import create_template_environment
from heurix.synthesizers.templating import TemplateError, render_yaml_template

TEMPLATES = Path(templating.__file__).resolve().parent.parent / "templates"
SCALARS = ["3.10", "true", "a: b", "x # y", "", "${{ matrix.os }}", "pytest && ruff", "null", "8000", "é", "- x", "'q'"]
SCRIPTS = ["echo ok", "echo a\n\necho b\n", "echo a\r\necho b", "\n", "one line\n", "  indented\n    more", "a: b"]


def _maybe(rng: random.Random, mapping: dict[str, Any]) -> dict[str, Any]:
    """Drop some keys and blank some values, to reach every branch of a template."""
    return {k: rng.choice([v, v, v, None]) for k, v in mapping.items() if rng.random() < 0.7}


def _env(rng: random.Random) -> dict[str, Any]:
    return {f"K{i}": rng.choice([*SCALARS, 1, True, "a\nb\n"]) for i in range(rng.randint(0, 3))}


def _some(rng: random.Random) -> list[Any]:
    return [rng.choice(SCALARS) for _ in range(rng.randint(0, 3))]


def _random_step(rng: random.Random) -> dict[str, Any]:
    return _maybe(
        rng,
        {
            "id": rng.choice(SCALARS),
            "name": rng.choice(SCALARS),
            "if": rng.choice(SCALARS),
            "uses": "actions/checkout@v4",
            "uses_comment": rng.choice(["v4", " v4\r\nx ", 4, ""]),
            "working-directory": rng.choice(SCALARS),
            "working_directory": "pkg",
            "shell": "bash",
            "continue-on-error": rng.choice([True, False]),
            "continue_on_error": True,
            "timeout-minutes": 5,
            "timeout_minutes": 0,
            "with": _env(rng),
            "run": rng.choice(SCRIPTS),
            "env": _env(rng),
        },
    )


def _random_job(rng: random.Random) -> dict[str, Any]:
    service = {"image": "redis:7", "env": _env(rng), "ports": ["6379:6379", 80], "options": "--health-cmd x"}
    return _maybe(
        rng,
        {
            "name": rng.choice(SCALARS),
            "needs": rng.choice(["build", "", [], _some(rng)]),
            "if": rng.choice(SCALARS),
            "runs-on": rng.choice(["ubuntu-latest", ["self-hosted", "x64"]]),
            "runs_on": "macos-latest",
            "timeout-minutes": rng.choice([30, 0]),
            "defaults": {"run": _maybe(rng, {"working-directory": "a", "working_directory": "b"})},
            "strategy": _maybe(
                rng,
                {"fail-fast": True, "fail_fast": True, "matrix": {"os": _some(rng), "python-version": ["3.10", 3]}},
            ),
            "services": {"redis": _maybe(rng, service), "3.10": {"image": "x"}},
            "steps": [_random_step(rng) for _ in range(rng.randint(0, 4))],
        },
    )


def _random_workflow(rng: random.Random) -> dict[str, Any]:
    trigger = {"branches": _some(rng), "paths": _some(rng), "paths-ignore": _some(rng)}
    return _maybe(
        rng,
        {
            "name": rng.choice(SCALARS),
            "permissions": {"contents": "read"},
            "concurrency": {"group": "${{ github.ref }}", "cancel-in-progress": True},
            "on": {"push": _maybe(rng, trigger), "pull_request": rng.choice([None, _maybe(rng, trigger)])},
            "jobs": {rng.choice(["test", "3.10", "e2e"]): _random_job(rng) for _ in range(rng.randint(0, 3))},
        },
    )


def _random_k8s(rng: random.Random) -> dict[str, Any]:
    probe = {"httpGet": {"path": "/", "port": 80}}
    resources = {"cpu": rng.choice(["50m", "1"]), "memory": "64Mi"}
    name = rng.choice(["app", "3.10", "a b"])
    backend = {"service": {"name": name, "port": {"number": 80}}}
    return {
        **dict.fromkeys(("app_name", "service_name", "ingress_name", "configmap_name", "secret_name"), name),
        **dict.fromkeys(("hpa_name", "cluster_name", "service_type", "ingress_class_name"), name),
        "namespace": rng.choice([None, "", "team-a"]),
        "replicas": rng.randint(1, 3),
        "pod_security_context": {"runAsNonRoot": True, "sysctls": [{"name": "x", "value": "0"}]},
        "volumes": rng.choice([[], [{"name": "tmp", "emptyDir": {}}]]),
        "container": {
            "name": name,
            "image": "app:latest",
            "ports": [{"containerPort": 80}] * rng.randint(1, 2),
            "resources": {"requests": resources, "limits": resources},
            "livenessProbe": rng.choice([None, probe]),
            "readinessProbe": rng.choice([None, probe]),
            "envFrom": rng.choice([None, [], [{"secretRef": {"name": "s"}}]]),
            "volumeMounts": rng.choice([[], [{"name": "tmp", "mountPath": "/tmp"}]]),
        },
        "ports": [{"protocol": "TCP", "port": 80, "targetPort": 8000}],
        "rules": [{"http": {"paths": [{"path": "/", "pathType": "Prefix", "backend": backend}]}}],
        "data": {"b": "true", "B": 1, "a": rng.choice(SCALARS)},
        "secret_keys": _some(rng),
        "min_replicas": 1,
        "max_replicas": 3,
        "scale_target_ref": {"apiVersion": "apps/v1", "kind": "Deployment", "name": name},
        "metrics": [{"type": "Resource", "resource": {"name": "cpu"}}],
        "nodes": [
            {
                "role": "control-plane",
                "kubeadmConfigPatches": [rng.choice(SCRIPTS) for _ in range(rng.randint(0, 2))],
                "extraPortMappings": [{"containerPort": 80, "hostPort": 80, "protocol": "TCP"}] * rng.randint(0, 2),
            }
        ],
    }


def _random_dependabot(rng: random.Random) -> dict[str, Any]:
    update = {"package-ecosystem": "pip", "directory": rng.choice(SCALARS), "schedule": {"interval": "weekly"}}
    return {"updates": [update, {**update, "open-pull-requests-limit": 5}][: rng.randint(0, 2)]}


def test_every_bundled_template_has_a_builtin() -> None:
    bundled = {path.relative_to(TEMPLATES).as_posix() for path in TEMPLATES.rglob("*.j2")}
    assert bundled - {"macros/actions.j2"} == set(BUILTIN_TEMPLATES)


@pytest.mark.parametrize("name", sorted(BUILTIN_TEMPLATES))
def test_builtin_matches_the_jinja2_template(name: str) -> None:
    make = {"workflows": _random_workflow, "dependabot": _random_dependabot, "k8s": _random_k8s}[name.split("/")[0]]
    template = create_template_environment().get_template(name)
    rng = random.Random(name)
    for _ in range(300 if name.startswith("workflows/") else 60):
        context = make(rng)
        assert render_builtin(name, context) == template.render(**context), context


def _go_repo(tmp_path: Path) -> Path:
    (tmp_path / "go.mod").write_text("module example.com/x\n\ngo 1.23\n", encoding="utf-8")
    (tmp_path / "main.go").write_text("package main\n\nfunc main() {}\n", encoding="utf-8")
    (tmp_path / ".heurix/templates").mkdir(parents=True)
    return tmp_path


def _custom_repo(tmp_path: Path, template: str) -> Path:
    repo = _go_repo(tmp_path)
    directory = repo / ".heurix/templates/workflows"
    directory.mkdir()
    (directory / "ci.yml.j2").write_text(template, encoding="utf-8")
    return repo


def _hx_without_jinja2(*args: str) -> subprocess.CompletedProcess[str]:
    code = (
        "import sys; sys.modules['jinja2'] = sys.modules['markupsafe'] = None\n"
        "from heurix.cli import app; sys.argv = ['hx', *sys.argv[1:]]; app()"
    )
    return subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True, check=False)


def test_generate_works_without_jinja2(tmp_path: Path) -> None:
    repo = _go_repo(tmp_path)  # its empty templates folder overrides nothing
    result = _hx_without_jinja2("generate", "--path", str(repo), "--yes")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "go test" in (repo / ".github/workflows/ci.yml").read_text(encoding="utf-8")


def test_own_templates_without_jinja2_say_what_to_install(tmp_path: Path) -> None:
    repo = _custom_repo(tmp_path, "name: Custom\n")
    result = _hx_without_jinja2("generate", "--path", str(repo), "--yes")
    assert result.returncode == 1
    assert "heurix[templates]" in result.stdout
    assert "Traceback" not in result.stderr
    assert not (repo / ".github").exists()


@pytest.mark.parametrize(
    "template", ["name: {{ nope }}\n", "name: {% if %}\n", "name: {{ x.__class__ }}\n", "a: b: c\n", "a: [\n"]
)
def test_broken_own_template_is_a_clear_error(tmp_path: Path, template: str) -> None:
    repo = _custom_repo(tmp_path, template)
    with pytest.raises(TemplateError, match=r"Can't render 'workflows/ci\.yml\.j2'"):
        render_yaml_template("workflows/ci.yml.j2", {"x": 1}, repo_root=repo)
