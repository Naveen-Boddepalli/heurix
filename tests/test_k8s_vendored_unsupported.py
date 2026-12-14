"""
Kubernetes manifests, vendored directories and unsupported ecosystems (D5-D9 in the 0.6.0
real-repo run).

Redis got a job for its vendored `deps/hiredis`; Spring PetClinic's dev-container Dockerfile
produced Kubernetes manifests next to its own and a CI job with no steps; the FastAPI template
installed five Playwright browsers named only in comments; and every Deployment set
`runAsNonRoot: true` for images that run as root, so their pods never started.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from heurix.cli import app
from heurix.core.context import ContainerContext, LanguageContext, ProjectContext
from heurix.detectors import K8S_NO_INTENT, analyze_repository
from heurix.detectors.docker_detector import is_app_dockerfile
from heurix.detectors.node_detector import _strip_js_comments
from heurix.synthesizers.kubernetes import KubernetesSynthesizer, _image_uid

runner = CliRunner()
yaml = YAML(typ="safe")


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _generate(root: Path, *extra: str) -> str:
    res = runner.invoke(app, ["generate", "--path", str(root), "--yes", "--no-explain", *extra])
    assert res.exit_code == 0, res.stdout
    return " ".join(res.stdout.split())


def _jobs(root: Path) -> dict[str, Any]:
    return yaml.load((root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]


def _pod_spec(root: Path) -> dict[str, Any]:
    return yaml.load((root / "k8s" / "deployment.yaml").read_text(encoding="utf-8"))["spec"]["template"]["spec"]


PYTHON_APP = {
    "requirements.txt": "flask\npytest\n",
    "app.py": "x = 1\n",
    "tests/test_app.py": "def test_x():\n    assert True\n",
}


# --- D5: vendored and tooling directories --------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "is_app"),
    [
        ("Dockerfile", True),
        ("services/api/Dockerfile", True),
        ("Dockerfile.prod", True),
        (".devcontainer/Dockerfile", False),
        (".github/actions/build/Dockerfile", False),
        ("tests/integration/Dockerfile", False),
        ("Dockerfile.test", False),
        ("e2e.Dockerfile", False),
        ("vendor/lib/Dockerfile", False),
        ("demos/apache-proxy/Dockerfile", False),
        ("examples/basic/Dockerfile", False),
    ],
)
def test_is_app_dockerfile(path: str, is_app: bool):
    assert is_app_dockerfile(path) is is_app


def test_vendored_dependency_gets_no_job(tmp_path: Path):
    _write(
        tmp_path,
        {
            "Makefile": "all:\n\tcc -o app src/app.c\ntest:\n\t./app\n",
            "src/app.c": "int main(void) { return 0; }\n",
            "deps/hiredis/CMakeLists.txt": "project(hiredis C)\n",
            "deps/hiredis/hiredis.c": "int x;\n",
        },
    )
    _generate(tmp_path, "--no-k8s")
    assert [j.get("defaults", {}).get("run", {}).get("working-directory", ".") for j in _jobs(tmp_path).values()] == [
        "."
    ]


def test_dev_container_dockerfile_is_not_the_app(tmp_path: Path):
    _write(tmp_path, {**PYTHON_APP, ".devcontainer/Dockerfile": "FROM mcr.microsoft.com/devcontainers/python\n"})
    context = analyze_repository(tmp_path)
    assert context.containers == []
    _generate(tmp_path)
    assert not (tmp_path / "k8s").exists()


def test_package_json_with_byte_order_mark_is_read(tmp_path: Path):
    pkg = json.dumps({"name": "app", "scripts": {"test": "vitest"}})
    (tmp_path / "package.json").write_text("﻿" + pkg, encoding="utf-8")
    context = analyze_repository(tmp_path)
    node = context.get_language("node")
    assert node is not None and node.test_cmd == "npm test"
    assert not context.warnings


# --- D6: Playwright browsers in comments ---------------------------------------------------------


def test_strip_js_comments_keeps_strings():
    source = "a // x\nurl: 'http://localhost:5173', // y\n/* projects: [\n firefox ] */ b `t//`\n"
    stripped = _strip_js_comments(source)
    assert "http://localhost:5173" in stripped and "`t//`" in stripped
    assert "firefox" not in stripped and "// y" not in stripped


def test_commented_playwright_projects_are_not_installed(tmp_path: Path):
    config = """\
import { defineConfig, devices } from '@playwright/test'
export default defineConfig({
  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
    // { name: 'firefox', use: { ...devices['Desktop Firefox'] } },
    /*
    { name: 'webkit', use: { ...devices['Desktop Safari'] } },
    { name: 'Microsoft Edge', use: { ...devices['Desktop Edge'], channel: 'msedge' } },
    */
  ],
})
"""
    pkg = {"name": "web", "scripts": {"test:e2e": "playwright test"}, "devDependencies": {"@playwright/test": "1"}}
    _write(tmp_path, {"package.json": json.dumps(pkg), "package-lock.json": "{}", "playwright.config.ts": config})
    context = analyze_repository(tmp_path)
    node = context.get_language("node")
    assert node is not None and node.playwright_browsers == ["chromium"]


# --- D7: Kubernetes manifests --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("user", "base", "uid"),
    [
        (None, "python:3.12-slim", None),
        ("root", "python:3.12", None),
        ("0", "python:3.12", None),
        ("1000", "python:3.12", 1000),
        ("10001:10001", "python:3.12", 10001),
        ("node", "node:24", 1000),
        ("app", "python:3.12", None),
        (None, "gcr.io/distroless/python3:nonroot", 65532),
    ],
)
def test_image_uid(user: str | None, base: str, uid: int | None):
    assert _image_uid(user, base) == uid


def _k8s_context(user: str | None, port: int = 8000, base: str = "python:3.12-slim") -> ProjectContext:
    return ProjectContext(
        repo_name="app",
        repo_root="",
        languages=[
            LanguageContext(
                language="python",
                runtime_version="3.12",
                version_source="default",
                package_manager="pip",
                install_cmd="x",
            )
        ],
        containers=[ContainerContext(dockerfile_path="Dockerfile", exposed_ports=[port], base_image=base, user=user)],
    )


def _deployment(context: ProjectContext) -> dict[str, Any]:
    files = KubernetesSynthesizer().synthesize(context)
    return yaml.load(files["k8s/deployment.yaml"])["spec"]["template"]["spec"]


def test_root_image_does_not_get_run_as_non_root():
    pod = _deployment(_k8s_context(user=None))
    assert "runAsNonRoot" not in pod["securityContext"]
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}


def test_numeric_user_runs_as_non_root():
    pod = _deployment(_k8s_context(user="10001"))
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 10001


def test_policy_run_as_user_covers_named_users():
    context = _k8s_context(user="app")
    context.policy_config = {"kubernetes": {"run_as_user": 1001}}
    pod = _deployment(context)
    assert pod["securityContext"]["runAsUser"] == 1001


def test_read_only_root_filesystem_gets_writable_tmp():
    pod = _deployment(_k8s_context(user="1000"))
    container = pod["containers"][0]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert {"name": "tmp", "mountPath": "/tmp"} in container["volumeMounts"]
    assert {"name": "tmp", "emptyDir": {}} in pod["volumes"]


def test_nginx_gets_its_cache_and_run_directories():
    pod = _deployment(_k8s_context(user=None, port=8080, base="nginx:1.27-alpine"))
    mounts = {m["mountPath"] for m in pod["containers"][0]["volumeMounts"]}
    assert mounts == {"/tmp", "/var/cache/nginx", "/var/run"}


def test_low_port_opens_unprivileged_ports():
    pod = _deployment(_k8s_context(user=None, port=80))
    assert pod["securityContext"]["sysctls"] == [{"name": "net.ipv4.ip_unprivileged_port_start", "value": "0"}]
    assert "sysctls" not in _deployment(_k8s_context(user=None, port=8080))["securityContext"]


def test_existing_manifests_skip_generation(tmp_path: Path):
    manifest = "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: petclinic\n"
    _write(tmp_path, {**PYTHON_APP, "Dockerfile": "FROM python:3.12\nEXPOSE 8000\n", "k8s/petclinic.yml": manifest})
    out = _generate(tmp_path)
    assert "No Kubernetes manifests: the repository already has Kubernetes manifests (k8s/petclinic.yml)" in out
    assert sorted(p.name for p in (tmp_path / "k8s").iterdir()) == ["petclinic.yml"]


def test_heurix_manifests_and_test_fixtures_do_not_skip_generation(tmp_path: Path):
    fixture = "apiVersion: v1\nkind: Service\nmetadata:\n  name: fixture\n"
    policy = "[ci]\ninclude_k8s = true\n"
    _write(
        tmp_path,
        {**PYTHON_APP, "Dockerfile": "FROM python:3.12\n", "tests/data/svc.yaml": fixture, ".heurix.toml": policy},
    )
    _generate(tmp_path)
    assert (tmp_path / "k8s" / "deployment.yaml").exists()
    # Regenerating over Heurix's own manifests still works, and they count as asking for Kubernetes.
    (tmp_path / ".heurix.toml").unlink()
    _generate(tmp_path)
    assert (tmp_path / "k8s" / "deployment.yaml").exists()


def test_helm_chart_skips_generation(tmp_path: Path):
    _write(
        tmp_path,
        {**PYTHON_APP, "Dockerfile": "FROM python:3.12\n", "charts/app/Chart.yaml": "apiVersion: v2\nname: app\n"},
    )
    assert analyze_repository(tmp_path).k8s_skip_reason is not None


def test_several_app_images_skip_generation(tmp_path: Path):
    files = {
        "vote/requirements.txt": "flask\n",
        "vote/app.py": "x = 1\n",
        "vote/Dockerfile": "FROM python:3.12\nEXPOSE 80\n",
        "worker/Dockerfile": "FROM mcr.microsoft.com/dotnet/sdk\n",
    }
    _write(tmp_path, files)
    out = _generate(tmp_path)
    assert "No Kubernetes manifests: it builds 2 images (vote/, worker/)" in out
    assert not (tmp_path / "k8s").exists()


def test_kubernetes_policy_overrides_the_skip(tmp_path: Path):
    files = {
        "vote/requirements.txt": "flask\n",
        "vote/app.py": "x = 1\n",
        "vote/Dockerfile": "FROM python:3.12\nEXPOSE 80\n",
        "worker/Dockerfile": "FROM python:3.12\n",
        ".heurix.toml": '[kubernetes]\nimage = "ghcr.io/acme/vote:1"\n',
    }
    _write(tmp_path, files)
    _generate(tmp_path)
    assert (tmp_path / "k8s" / "deployment.yaml").exists()


OLD_DEPLOYMENT = """\
# Synthesized deterministically by Heurix (hx)
apiVersion: apps/v1
kind: Deployment
metadata:
  name: app
  labels:
    app: app
spec:
  replicas: 2
  selector:
    matchLabels:
      app: app
  template:
    metadata:
      labels:
        app: app
    spec:
      securityContext:
        runAsNonRoot: true
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: app
          image: app:latest
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop:
                - ALL
          ports:
            - containerPort: 8000
"""


def test_regenerating_drops_run_as_non_root_for_a_root_image(tmp_path: Path):
    _write(
        tmp_path,
        {
            **PYTHON_APP,
            "Dockerfile": "FROM python:3.12\nEXPOSE 8000\n",
            ".git/config": '[remote "origin"]\n\turl = https://github.com/acme/app.git\n',
            "k8s/deployment.yaml": OLD_DEPLOYMENT,
        },
    )
    out = _generate(tmp_path)
    assert "securityContext.runAsNonRoot: removed" in out
    pod = _pod_spec(tmp_path)
    assert "runAsNonRoot" not in pod["securityContext"]
    assert {"name": "tmp", "emptyDir": {}} in pod["volumes"]


# --- D8: unsupported ecosystems ------------------------------------------------------------------


def test_unsupported_language_with_dockerfile_gets_no_empty_ci_job(tmp_path: Path):
    _write(
        tmp_path,
        {
            "pom.xml": "<project/>\n",
            "Dockerfile": "FROM eclipse-temurin:21\nUSER 1000\nEXPOSE 8080\n",
            ".heurix.toml": "[ci]\ninclude_k8s = true\n",
        },
    )
    out = _generate(tmp_path)
    assert "No CI workflow: found pom.xml (Java (Maven)), which Heurix doesn't support yet" in out
    assert not (tmp_path / ".github" / "workflows").exists()
    assert (tmp_path / "k8s" / "deployment.yaml").exists()
    res = runner.invoke(app, ["check", "--path", str(tmp_path), "--format", "json"])
    assert json.loads(res.stdout)["findings"] == []


def test_petclinic_like_repository_is_reported_as_unsupported(tmp_path: Path):
    _write(
        tmp_path,
        {
            "pom.xml": "<project/>\n",
            "build.gradle": "plugins {}\n",
            ".devcontainer/Dockerfile": "FROM mcr.microsoft.com/devcontainers/java\n",
            "docker-compose.yml": "services:\n  mysql:\n    image: mysql:9\n",
        },
    )
    out = _generate(tmp_path)
    assert "Nothing to Generate" in out and "pom.xml (Java (Maven))" in out
    assert not (tmp_path / ".github").exists()


def test_allow_empty_still_writes_a_scaffold(tmp_path: Path):
    _generate(tmp_path, "--allow-empty", "--no-k8s")
    assert list(_jobs(tmp_path)) == ["test"]


# --- D9: setup actions ---------------------------------------------------------------------------


def _step(job: dict[str, Any], action: str) -> dict[str, Any] | None:
    return next((s for s in job["steps"] if action in s.get("uses", "")), None)


def test_bun_version_comes_from_package_manager(tmp_path: Path):
    pkg = {"name": "app", "packageManager": "bun@1.3.2", "scripts": {"test": "vitest"}}
    _write(tmp_path, {"package.json": json.dumps(pkg), "bun.lock": ""})
    _generate(tmp_path, "--no-k8s")
    setup = _step(_jobs(tmp_path)["test"], "oven-sh/setup-bun")
    assert setup is not None and setup["with"] == {"bun-version-file": "package.json"}


def test_bun_version_comes_from_tool_versions(tmp_path: Path):
    pkg = {"name": "app", "scripts": {"test": "vitest"}}
    _write(tmp_path, {"package.json": json.dumps(pkg), "bun.lock": "", ".tool-versions": "bun 1.3.2\n"})
    _generate(tmp_path, "--no-k8s")
    setup = _step(_jobs(tmp_path)["test"], "oven-sh/setup-bun")
    assert setup is not None and setup["with"] == {"bun-version-file": ".tool-versions"}


def test_go_toolchain_line_sets_the_version_and_check_accepts_the_minimum(tmp_path: Path):
    _write(
        tmp_path,
        {"go.mod": "module example.com/app\n\ngo 1.27.0\n\ntoolchain go1.27.4\n", "main.go": "package main\n"},
    )
    _generate(tmp_path, "--no-k8s")
    setup = _step(_jobs(tmp_path)["test"], "actions/setup-go")
    assert setup is not None and str(setup["with"]["go-version"]) == "1.27.4"

    workflow = tmp_path / ".github" / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text(encoding="utf-8").replace("1.27.4", "1.27"), encoding="utf-8")
    res = runner.invoke(app, ["check", "--path", str(tmp_path), "--format", "json"])
    assert [f for f in json.loads(res.stdout)["findings"] if "go" in f["issue"].lower()] == []


def test_uv_job_sets_python_once(tmp_path: Path):
    _write(
        tmp_path,
        {
            "pyproject.toml": '[project]\nname = "x"\nversion = "0.1"\n\n[dependency-groups]\ndev = ["pytest"]\n',
            "uv.lock": "",
            ".python-version": "3.13\n",
            "tests/test_x.py": "def test_x():\n    assert True\n",
        },
    )
    _generate(tmp_path, "--no-k8s")
    job = _jobs(tmp_path)["test"]
    assert _step(job, "actions/setup-python") is None
    uv = _step(job, "astral-sh/setup-uv")
    assert uv is not None and str(uv["with"]["python-version"]) == "3.13"
    res = runner.invoke(app, ["check", "--path", str(tmp_path), "--format", "json"])
    assert json.loads(res.stdout)["findings"] == []


# --- Kubernetes only when the repository asks for it ----------------------------------------------


def test_dockerfile_alone_gets_no_kubernetes_manifests(tmp_path: Path):
    _write(tmp_path, {**PYTHON_APP, "Dockerfile": "FROM python:3.12\nEXPOSE 8000\n"})
    assert analyze_repository(tmp_path).k8s_skip_reason == K8S_NO_INTENT
    out = _generate(tmp_path)
    assert not (tmp_path / "k8s").exists()
    assert (tmp_path / ".github" / "workflows" / "ci.yml").exists()
    assert "No Kubernetes manifests: nothing in the repository asks for them" in out
    assert "include_k8s = true" in out


@pytest.mark.parametrize(
    "policy",
    ["[ci]\ninclude_k8s = true\n", "[kubernetes]\nport = 8000\n", "[k8s]\nport = 8000\n"],
    ids=["include_k8s", "kubernetes-section", "k8s-alias"],
)
def test_policy_that_asks_for_kubernetes_gets_manifests(tmp_path: Path, policy: str):
    _write(tmp_path, {**PYTHON_APP, "Dockerfile": "FROM python:3.12\nEXPOSE 8000\n", ".heurix.toml": policy})
    assert analyze_repository(tmp_path).k8s_skip_reason is None
    _generate(tmp_path)
    assert (tmp_path / "k8s" / "deployment.yaml").exists()


def test_include_k8s_false_or_empty_section_does_not_ask_for_kubernetes(tmp_path: Path):
    _write(tmp_path, {**PYTHON_APP, "Dockerfile": "FROM python:3.12\n", ".heurix.toml": "[ci]\ninclude_k8s = false\n"})
    assert analyze_repository(tmp_path).k8s_skip_reason == K8S_NO_INTENT
    (tmp_path / ".heurix.toml").write_text("[kubernetes]\n", encoding="utf-8")
    assert analyze_repository(tmp_path).k8s_skip_reason == K8S_NO_INTENT


def test_hand_written_k8s_folder_is_not_heurix_output(tmp_path: Path):
    # Someone else's k8s/ is the repository's own manifests, which skip generation for that reason instead.
    deployment = "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: app\n"
    _write(tmp_path, {**PYTHON_APP, "Dockerfile": "FROM python:3.12\n", "k8s/app.yaml": deployment})
    reason = analyze_repository(tmp_path).k8s_skip_reason
    assert reason is not None and "already has Kubernetes manifests (k8s/app.yaml)" in reason


def test_no_kubernetes_prompt_when_manifests_would_be_skipped(tmp_path: Path):
    from heurix.ui.prompts import resolve_context_ambiguities

    _write(tmp_path, {**PYTHON_APP, "Dockerfile": "FROM python:3.12\n"})
    context = analyze_repository(tmp_path)

    def _forbid(**_kwargs: Any) -> bool:
        raise AssertionError("k8s prompt asked although the manifests would be skipped")

    _, include_k8s = resolve_context_ambiguities(
        context, include_k8s=True, k8s_policy_explicit=False, services_policy_explicit=False, k8s_prompt=_forbid
    )
    assert include_k8s is True
