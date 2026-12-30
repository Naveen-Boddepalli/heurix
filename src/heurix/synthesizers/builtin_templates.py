"""
The bundled templates written in plain Python, so the default install needs no Jinja2.

Each function writes the same text as the ``templates/*.j2`` file it is registered under, which a
test checks. Those files are still shipped: repositories with their own templates render through
Jinja2 (see custom_templates.py) and can import from or fall back to them. Change both together.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from heurix.synthesizers.templating import yaml_block, yaml_scalar

HEADER = "# Synthesized deterministically by Heurix (hx)"


def _either(mapping: Mapping[str, Any], key: str, fallback: str, default: Any = None) -> Any:
    """``key``'s value unless it is missing or None, then ``fallback``'s: the dashed and underscored spellings."""
    value = mapping.get(key)
    return value if value is not None else mapping.get(fallback, default)


def _metadata(name: str, namespace: str | None, app_name: str | None = None) -> list[str]:
    lines = ["metadata:", f"  name: {yaml_scalar(name)}"]
    if namespace:
        lines.append(f"  namespace: {yaml_scalar(namespace)}")
    if app_name is not None:
        lines += ["  labels:", f"    app: {yaml_scalar(app_name)}"]
    return lines


def _literal_lines(text: str) -> list[str] | None:
    """The lines of a ``|`` block for multi-line text, or None when it fits a plain scalar."""
    text = text.replace("\r\n", "\n")
    if "\n" in text and text.strip("\n"):
        return text.rstrip("\n").split("\n")
    return None


def _step(step: Mapping[str, Any]) -> list[str]:
    entries: list[str] = []
    for key in ("id", "name", "if"):
        if step.get(key):
            entries.append(f"{key}: {yaml_scalar(step[key])}")
    if step.get("uses"):
        comment = step.get("uses_comment")
        suffix = "  # " + str(comment).replace("\n", " ").replace("\r", "").strip() if comment else ""
        entries.append(f"uses: {yaml_scalar(step['uses'])}{suffix}")
    working_dir = _either(step, "working-directory", "working_directory")
    if working_dir:
        entries.append(f"working-directory: {yaml_scalar(working_dir)}")
    if step.get("shell"):
        entries.append(f"shell: {yaml_scalar(step['shell'])}")
    for key in ("continue-on-error", "timeout-minutes"):
        value = _either(step, key, key.replace("-", "_"))
        if value is not None:
            entries.append(f"{key}: {yaml_scalar(value)}")
    if step.get("with"):
        entries.append("with:\n" + yaml_block(step["with"], indent=10))
    if step.get("run"):
        script = _literal_lines(step["run"])
        if script is None:
            entries.append(f"run: {yaml_scalar(step['run'])}")
        else:
            entries.append("\n".join(["run: |", *(" " * 10 + line if line else "" for line in script)]))
    if step.get("env"):
        entries.append("env:\n" + yaml_block(step["env"], indent=10))
    return [("        " if index else "      - ") + entry for index, entry in enumerate(entries)]


def _job(job_id: str, job: Mapping[str, Any]) -> list[str]:
    lines = [f"  {yaml_scalar(job_id)}:"]
    if job.get("name") is not None:
        lines.append(f"    name: {yaml_scalar(job['name'])}")
    needs = job.get("needs")
    if isinstance(needs, str):
        lines.append(f"    needs: {yaml_scalar(needs)}")
    elif needs:
        lines += ["    needs:", *(f"      - {yaml_scalar(dep)}" for dep in needs)]
    if job.get("if") is not None:
        lines.append(f"    if: {yaml_scalar(job['if'])}")
    lines.append(f"    runs-on: {yaml_scalar(_either(job, 'runs-on', 'runs_on', 'ubuntu-latest'))}")
    if job.get("timeout-minutes") is not None:
        lines.append(f"    timeout-minutes: {yaml_scalar(job['timeout-minutes'])}")

    run_defaults = (job.get("defaults") or {}).get("run")
    if run_defaults:
        working_dir = _either(run_defaults, "working-directory", "working_directory")
        if working_dir is not None:
            lines += ["    defaults:", "      run:", f"        working-directory: {yaml_scalar(working_dir)}"]

    strategy = job.get("strategy") or {}
    if strategy.get("matrix"):
        fail_fast = _either(strategy, "fail-fast", "fail_fast", False)
        lines += ["    strategy:", f"      fail-fast: {yaml_scalar(fail_fast)}", "      matrix:"]
        for axis, values in strategy["matrix"].items():
            lines += [f"        {yaml_scalar(axis)}:", *(f"          - {yaml_scalar(value)}" for value in values)]

    if job.get("services"):
        lines.append("    services:")
        for name, service in job["services"].items():
            lines += [f"      {yaml_scalar(name)}:", f"        image: {yaml_scalar(service.get('image'))}"]
            if service.get("env"):
                lines += ["        env:", yaml_block(service["env"], indent=10)]
            if service.get("ports"):
                lines += ["        ports:", *(f"          - {yaml_scalar(port)}" for port in service["ports"])]
            if service.get("options"):
                lines.append(f"        options: {yaml_scalar(service['options'])}")

    if job.get("steps"):
        lines.append("    steps:")
        for step in job["steps"]:
            lines += _step(step)
    else:
        lines.append("    steps: []")
    return lines


def _workflow(ctx: Mapping[str, Any]) -> list[str]:
    lines = [
        HEADER,
        "# Non-destructive updates: preserve blocks marked with # @heurix:preserve",
        f"name: {yaml_scalar('CI' if ctx.get('name') is None else ctx['name'])}",
    ]
    for section in ("permissions", "concurrency"):
        if ctx.get(section):
            lines.append(f"{section}:")
            lines += [f"  {yaml_scalar(key)}: {yaml_scalar(value)}" for key, value in ctx[section].items()]
    lines.append("on:")
    for event, config in (ctx.get("on") or {}).items():
        if config is None:
            continue
        lines.append(f"  {yaml_scalar(event)}:")
        for key in ("branches", "paths", "paths-ignore"):
            if config.get(key):
                lines += [f"    {key}:", *(f"      - {yaml_scalar(item)}" for item in config[key])]
    lines.append("jobs:")
    for job_id, job in (ctx.get("jobs") or {}).items():
        lines += _job(job_id, job)
    return lines


def _dependabot(ctx: Mapping[str, Any]) -> list[str]:
    lines = [HEADER, "version: 2", "updates:" if ctx["updates"] else "updates: []"]
    for update in ctx["updates"]:
        lines += [
            f"  - package-ecosystem: {yaml_scalar(update['package-ecosystem'])}",
            f"    directory: {yaml_scalar(update['directory'])}",
            "    schedule:",
            f"      interval: {yaml_scalar(update['schedule']['interval'])}",
            f"    open-pull-requests-limit: {yaml_scalar(update.get('open-pull-requests-limit', 10))}",
        ]
    return lines


def _deployment(ctx: Mapping[str, Any]) -> list[str]:
    app = yaml_scalar(ctx["app_name"])
    container = ctx["container"]
    requests, limits = container["resources"]["requests"], container["resources"]["limits"]
    lines = [
        HEADER,
        "apiVersion: apps/v1",
        "kind: Deployment",
        *_metadata(ctx["app_name"], ctx["namespace"], ctx["app_name"]),
        "spec:",
        f"  replicas: {ctx['replicas']}",
        "  selector:",
        "    matchLabels:",
        f"      app: {app}",
        "  template:",
        "    metadata:",
        "      labels:",
        f"        app: {app}",
        "    spec:",
        "      securityContext:",
        yaml_block(ctx["pod_security_context"], indent=8),
        "      containers:",
        f"        - name: {yaml_scalar(container['name'])}",
        f"          image: {yaml_scalar(container['image'])}",
        "          securityContext:",
        "            allowPrivilegeEscalation: false",
        "            readOnlyRootFilesystem: true",
        "            capabilities:",
        "              drop:",
        "                - ALL",
        "          ports:",
        *(f"            - containerPort: {port['containerPort']}" for port in container["ports"]),
        "          resources:",
        "            requests:",
        f"              cpu: {yaml_scalar(requests['cpu'])}",
        f"              memory: {yaml_scalar(requests['memory'])}",
        "            limits:",
        f"              cpu: {yaml_scalar(limits['cpu'])}",
        f"              memory: {yaml_scalar(limits['memory'])}",
    ]
    for probe in ("livenessProbe", "readinessProbe"):
        if container[probe] is not None:
            lines += [f"          {probe}:", yaml_block(container[probe], indent=12)]
    for key in ("envFrom", "volumeMounts"):
        if container[key]:
            lines += [f"          {key}:", yaml_block(container[key], indent=12)]
    if ctx["volumes"]:
        lines += ["      volumes:", yaml_block(ctx["volumes"], indent=8)]
    return lines


def _service(ctx: Mapping[str, Any]) -> list[str]:
    lines = [
        HEADER,
        "apiVersion: v1",
        "kind: Service",
        *_metadata(ctx["service_name"], ctx["namespace"], ctx["app_name"]),
        "spec:",
        f"  type: {yaml_scalar(ctx['service_type'])}",
        "  selector:",
        f"    app: {yaml_scalar(ctx['app_name'])}",
        "  ports:",
    ]
    for port in ctx["ports"]:
        lines += [
            f"    - protocol: {yaml_scalar(port['protocol'])}",
            f"      port: {port['port']}",
            f"      targetPort: {port['targetPort']}",
        ]
    return lines


def _ingress(ctx: Mapping[str, Any]) -> list[str]:
    lines = [
        HEADER,
        "apiVersion: networking.k8s.io/v1",
        "kind: Ingress",
        *_metadata(ctx["ingress_name"], ctx["namespace"]),
        "spec:",
        f"  ingressClassName: {yaml_scalar(ctx['ingress_class_name'])}",
        "  rules:",
    ]
    for rule in ctx["rules"]:
        lines += ["    - http:", "        paths:"]
        for entry in rule["http"]["paths"]:
            service = entry["backend"]["service"]
            lines += [
                f"          - path: {yaml_scalar(entry['path'])}",
                f"            pathType: {yaml_scalar(entry['pathType'])}",
                "            backend:",
                "              service:",
                f"                name: {yaml_scalar(service['name'])}",
                "                port:",
                f"                  number: {service['port']['number']}",
            ]
    return lines


def _configmap(ctx: Mapping[str, Any]) -> list[str]:
    return [
        HEADER,
        "apiVersion: v1",
        "kind: ConfigMap",
        *_metadata(ctx["configmap_name"], ctx["namespace"], ctx["app_name"]),
        "data:",
        *(f"  {yaml_scalar(key)}: {yaml_scalar(str(value))}" for key, value in sorted(ctx["data"].items())),
    ]


def _secret(ctx: Mapping[str, Any]) -> list[str]:
    return [
        HEADER,
        "apiVersion: v1",
        "kind: Secret",
        *_metadata(ctx["secret_name"], ctx["namespace"], ctx["app_name"]),
        "type: Opaque",
        "stringData:",
        *(f"  {yaml_scalar(key)}: CHANGE_ME" for key in ctx["secret_keys"]),
    ]


def _hpa(ctx: Mapping[str, Any]) -> list[str]:
    target = ctx["scale_target_ref"]
    return [
        HEADER,
        "apiVersion: autoscaling/v2",
        "kind: HorizontalPodAutoscaler",
        *_metadata(ctx["hpa_name"], ctx["namespace"], ctx["app_name"]),
        "spec:",
        "  scaleTargetRef:",
        f"    apiVersion: {yaml_scalar(target['apiVersion'])}",
        f"    kind: {yaml_scalar(target['kind'])}",
        f"    name: {yaml_scalar(target['name'])}",
        f"  minReplicas: {ctx['min_replicas']}",
        f"  maxReplicas: {ctx['max_replicas']}",
        "  metrics:",
        yaml_block(ctx["metrics"], indent=4),
    ]


def _kind_config(ctx: Mapping[str, Any]) -> list[str]:
    lines = [
        HEADER,
        "kind: Cluster",
        "apiVersion: kind.x-k8s.io/v1alpha4",
        *_metadata(ctx["cluster_name"], None),
        "nodes:",
    ]
    for node in ctx["nodes"]:
        lines.append(f"  - role: {yaml_scalar(node['role'])}")
        if node["kubeadmConfigPatches"]:
            lines.append("    kubeadmConfigPatches:")
            for patch in node["kubeadmConfigPatches"]:
                patch_lines = _literal_lines(patch)
                if patch_lines is None:
                    lines.append(f"      - {yaml_scalar(patch)}")
                else:
                    lines += ["      - |", *("        " + line if line else "" for line in patch_lines)]
        if node["extraPortMappings"]:
            lines.append("    extraPortMappings:")
            for mapping in node["extraPortMappings"]:
                lines += [
                    f"      - containerPort: {mapping['containerPort']}",
                    f"        hostPort: {mapping['hostPort']}",
                    f"        protocol: {yaml_scalar(mapping['protocol'])}",
                ]
    return lines


BUILTIN_TEMPLATES: dict[str, Callable[[Mapping[str, Any]], list[str]]] = {
    "workflows/ci.yml.j2": _workflow,
    "dependabot/dependabot.yml.j2": _dependabot,
    "k8s/deployment.yaml.j2": _deployment,
    "k8s/service.yaml.j2": _service,
    "k8s/ingress.yaml.j2": _ingress,
    "k8s/configmap.yaml.j2": _configmap,
    "k8s/secret.yaml.j2": _secret,
    "k8s/hpa.yaml.j2": _hpa,
    "k8s/kind-config.yaml.j2": _kind_config,
}


def render_builtin(template_name: str, context: Mapping[str, Any]) -> str:
    return "\n".join(BUILTIN_TEMPLATES[template_name](context)) + "\n"
