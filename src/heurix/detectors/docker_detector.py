"""
Docker and Docker Compose Detector.
"""

from __future__ import annotations

import posixpath
import re
from typing import Any

from ruamel.yaml import YAML

from heurix.core.context import ContainerContext, ProjectContext, ServiceRequirement
from heurix.core.indexer import RepoIndexer
from heurix.core.monorepo import VENDORED_DIRS
from heurix.detectors.base import BaseDetector
from heurix.detectors.service_reconciler import is_backing_service_image, resolve_compose_value


def _parse_port_token(token: str) -> list[int]:
    """Parse a single port or 'start-end' range token within valid bounds (1-65535)."""
    cleaned = token.strip()
    if not cleaned:
        return []

    if "-" in cleaned:
        start_str, end_str = cleaned.split("-", 1)
        start_str, end_str = start_str.strip(), end_str.strip()
        if start_str.isdigit() and end_str.isdigit():
            start, end = int(start_str), int(end_str)
            if 1 <= start <= end <= 65535:
                return list(range(start, end + 1))
        return []

    if cleaned.isdigit():
        port = int(cleaned)
        if 1 <= port <= 65535:
            return [port]

    return []


def extract_container_ports(port_entry: Any) -> list[int]:
    """
    Extract internal container port(s) from Docker Compose port definitions:
    - 80 -> [80]
    - "8080:80" -> [80]
    - "127.0.0.1:8080:80/tcp" -> [80]
    - "3000-3002:4000-4002" -> [4000, 4001, 4002]
    - {"target": 80, "published": 8080} -> [80]
    """
    if isinstance(port_entry, bool) or port_entry is None:
        return []

    if isinstance(port_entry, int):
        return [port_entry] if 1 <= port_entry <= 65535 else []

    if isinstance(port_entry, dict):
        target = port_entry.get("target")
        if target is None or isinstance(target, bool):
            return []
        if isinstance(target, int):
            return [target] if 1 <= target <= 65535 else []
        return _parse_port_token(str(target).strip("'\""))

    s = str(port_entry).strip().strip("'\"")
    if not s:
        return []

    # Strip protocol suffix (/tcp, /udp, /sctp)
    if "/" in s:
        s = s.split("/", 1)[0]

    # Split colon tokens: host:container, ip:host:container, or container
    container_token = s.split(":")[-1].strip()
    return _parse_port_token(container_token)


class DockerDetector(BaseDetector):
    @property
    def name(self) -> str:
        return "Docker"

    def detect(self, indexer: RepoIndexer) -> bool:
        indicators = [
            "Dockerfile",
            "docker-compose.yml",
            "docker-compose.yaml",
            "compose.yml",
            "compose.yaml",
        ]
        return any(indexer.has_file(f) for f in indicators) or bool(indexer.find_files("*Dockerfile*"))

    def analyze(self, indexer: RepoIndexer, context: ProjectContext) -> None:
        context.add_explain("Analyzing Docker configurations...")

        yaml = YAML(typ="safe")

        # 1. Inspect Dockerfile
        dockerfiles = indexer.find_by_name("Dockerfile") + [
            f for f in indexer.find_files("Dockerfile*") if "/" not in f
        ]
        # Root Dockerfiles first, then by depth and path: the first container with a port is the
        # app's (Kubernetes uses it), and a set's order changes from run to run.
        skipped = sorted({f for f in dockerfiles if not is_app_dockerfile(f)})
        if skipped:
            context.add_explain(
                f"Skipped {len(skipped)} Dockerfile(s) for dev containers, tests or vendored code: {', '.join(skipped[:3])}"
            )
        app_dockerfiles = {f for f in dockerfiles if is_app_dockerfile(f)}
        for df_name in sorted(app_dockerfiles, key=lambda path: (path.count("/"), path)):
            content = indexer.read_text(df_name)
            if not content:
                continue

            exposed_ports: list[int] = []
            base_image = ""
            build_target = None
            user: str | None = None
            has_healthcheck = bool(re.search(r"^\s*HEALTHCHECK", content, re.MULTILINE))

            # Inside Dockerfile loop: capture final stage image and build target
            for line in content.splitlines():
                line_clean = line.strip()
                if line_clean.upper().startswith("FROM "):
                    parts = line_clean.split()
                    user = None  # each stage starts as its base image's user
                    if len(parts) >= 2:
                        base_image = parts[1]
                        upper_parts = [p.upper() for p in parts]
                        if "AS" in upper_parts:
                            as_idx = upper_parts.index("AS")
                            if as_idx + 1 < len(parts):
                                build_target = parts[as_idx + 1]
                        else:
                            build_target = None
                elif line_clean.upper().startswith("USER "):
                    user = line_clean[5:].strip() or None
                elif line_clean.upper().startswith("EXPOSE "):
                    parts = line_clean.replace("EXPOSE", "").strip().split()
                    for p in parts:
                        clean_p = p.split("/")[0]
                        if clean_p.isdigit():
                            exposed_ports.append(int(clean_p))

            context.containers.append(
                ContainerContext(
                    dockerfile_path=df_name,
                    exposed_ports=exposed_ports,
                    base_image=base_image,
                    has_healthcheck=has_healthcheck,
                    build_target=build_target,
                    user=user,
                )
            )
            context.add_explain(
                f"Parsed Dockerfile '{df_name}': base={base_image}, exposed={exposed_ports}, healthcheck={has_healthcheck}, build_target={build_target}, user={user or 'root'}"
            )

        # 2. Inspect docker-compose.yml / compose.yml
        compose_files = [
            f
            for f in ["docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"]
            if indexer.has_file(f)
        ]

        for cf in compose_files:
            content = indexer.read_text(cf)
            if not content:
                continue
            try:
                data = yaml.load(content)
                if not isinstance(data, dict):
                    continue
                services = data.get("services") or {}
                if not isinstance(services, dict):
                    continue
                consumers = _compose_consumers(services)
                for svc_name, svc_cfg in services.items():
                    if isinstance(svc_cfg, dict):
                        self._add_compose_service(context, cf, str(svc_name), svc_cfg, consumers)
            except Exception as e:
                context.add_explain(f"Warning: Failed to parse {cf}: {e}")

    @staticmethod
    def _add_compose_service(
        context: ProjectContext,
        cf: str,
        svc_name: str,
        svc_cfg: dict[str, Any],
        consumers: dict[str, list[list[str]]],
    ) -> None:
        """Turn one compose service into a CI service container, if it's a backing service."""
        # A service compose builds is the app (or a tool) itself: its image exists only after
        # `docker compose build`, so a runner can't pull it even when `image:` names it.
        if "build" in svc_cfg:
            context.add_explain(f"Skipping '{svc_name}' from {cf}: compose builds it, so CI can't pull its image")
            return
        raw_image = svc_cfg.get("image")
        if not raw_image:
            context.add_explain(f"Skipping service '{svc_name}' without image from CI backing services")
            return
        image = resolve_compose_value(str(raw_image))
        if not image:
            context.add_explain(
                f"Skipping '{svc_name}' from {cf}: its image '{raw_image}' needs variables CI doesn't set"
            )
            return
        if not is_backing_service_image(image):
            context.add_explain(
                f"Skipping '{svc_name}' ({image}) from {cf}: not a database, cache or queue that tests connect to"
            )
            return

        ports_raw = svc_cfg.get("ports") or []
        parsed_ports: list[int] = []
        if isinstance(ports_raw, list):
            for pr in ports_raw:
                if isinstance(pr, str):
                    resolved_port = resolve_compose_value(pr)
                    if resolved_port is None:
                        continue
                    pr = resolved_port
                for port in extract_container_ports(pr):
                    if port not in parsed_ports:
                        parsed_ports.append(port)

        env_raw = svc_cfg.get("environment") or {}
        raw_pairs: list[tuple[str, str]] = []
        if isinstance(env_raw, dict):
            raw_pairs = [(str(k), str(v)) for k, v in env_raw.items() if v is not None]
        elif isinstance(env_raw, list):
            for item in env_raw:
                if "=" in str(item):
                    k, v = str(item).split("=", 1)
                    raw_pairs.append((k.strip(), v.strip()))

        parsed_env: dict[str, str] = {}
        for k, v in raw_pairs:
            resolved = resolve_compose_value(v)
            if resolved is None:
                context.add_explain(f"Skipping unresolved variable '{k}={v}' on compose service '{svc_name}'")
                continue
            parsed_env[k] = resolved

        if any(s.name.lower() == svc_name.lower() for s in context.services):
            return
        context.services.append(
            ServiceRequirement(
                name=svc_name,
                image=image,
                ports=parsed_ports,
                env=parsed_env,
                source_file=cf,
                consumer_dirs=consumers.get(svc_name, []),
            )
        )
        users = ", ".join(dirs[0] for dirs in consumers.get(svc_name, []))
        context.add_explain(
            f"Detected Service from {cf}: '{svc_name}' (image: {image}, ports: {parsed_ports})"
            + (f", used by the code in {users}" if users else "")
        )


# Directories whose Dockerfiles build test fixtures or tooling, not the application.
_NON_APP_DOCKERFILE_DIRS = VENDORED_DIRS | frozenset(
    {
        "test",
        "tests",
        "testing",
        "testdata",
        "__tests__",
        "e2e",
        "fixtures",
        "fixture",
        "examples",
        "example",
        "demos",
        "demo",
        "samples",
        "sample",
    }
)


def is_app_dockerfile(path: str) -> bool:
    """
    False for Dockerfiles that don't build the application: a dev container or CI image
    (`.devcontainer/Dockerfile`, any hidden directory), test, example and demo images
    (`tests/Dockerfile`, `Dockerfile.test`, `demos/proxy/Dockerfile`), and vendored code
    (`vendor/`, `deps/`).
    """
    parts = path.split("/")
    if any(part.startswith(".") or part.lower() in _NON_APP_DOCKERFILE_DIRS for part in parts[:-1]):
        return False
    name = parts[-1].lower()
    return not any(tag in re.split(r"[._-]", name) for tag in ("test", "tests", "e2e", "ci", "devcontainer"))


def _clean_dir(path: str) -> str:
    """Normalise a compose-relative directory: no './', no trailing '/', '.' for the root."""
    norm = posixpath.normpath(path.replace("\\", "/").strip() or ".")
    return "." if norm in ("", ".") else norm.lstrip("/")


def _build_dirs(build: Any) -> list[str]:
    """Directories a compose ``build:`` points at, most specific first."""
    if isinstance(build, str):
        context_dir, dockerfile = build, None
    elif isinstance(build, dict):
        context_dir, dockerfile = str(build.get("context") or "."), build.get("dockerfile")
    else:
        return []
    if "://" in context_dir or context_dir.startswith("git@"):
        return []
    context_dir = _clean_dir(context_dir)
    dirs: list[str] = []
    if isinstance(dockerfile, str) and dockerfile.strip():
        dockerfile_dir = _clean_dir(posixpath.join(context_dir, posixpath.dirname(dockerfile.strip())))
        if not dockerfile_dir.startswith(".."):
            dirs.append(dockerfile_dir)
    if not context_dir.startswith("..") and context_dir not in dirs:
        dirs.append(context_dir)
    return dirs


def _depends_on(svc_cfg: dict[str, Any]) -> list[str]:
    names: list[str] = []
    depends = svc_cfg.get("depends_on")
    if isinstance(depends, (dict, list)):
        names.extend(str(n) for n in depends)
    links = svc_cfg.get("links")
    if isinstance(links, list):
        names.extend(str(link).split(":", 1)[0] for link in links)
    return names


def _compose_consumers(services: dict[Any, Any]) -> dict[str, list[list[str]]]:
    """Map each compose service to the source directories of the built services that depend on it."""
    consumers: dict[str, list[list[str]]] = {}
    for svc_cfg in services.values():
        if not isinstance(svc_cfg, dict) or "build" not in svc_cfg:
            continue
        dirs = _build_dirs(svc_cfg.get("build"))
        if not dirs:
            continue
        for dep in _depends_on(svc_cfg):
            entry = consumers.setdefault(dep, [])
            if dirs not in entry:
                entry.append(dirs)
    return consumers
