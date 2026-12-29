"""
Backing-service reconciliation.

Language detectors infer services from client libraries (e.g. ``psycopg`` ->
``postgres``) while the Docker detector adds services declared in compose files
under the user's own names (e.g. ``db``). Left alone, a repo with both produces
two Postgres containers that both bind host port 5432, so the CI job cannot
start. This pass runs after every detector and:

1. Merges services of the same kind and scope into one entry.
2. Makes sure every Postgres service has credentials, because the official
   image refuses to start without ``POSTGRES_PASSWORD``.
3. Drops services that can't start because another one has their port.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from heurix.core.context import ProjectContext, ServiceRequirement
from heurix.core.indexer import RepoIndexer
from heurix.detectors.python_detector import _extract_pg_credentials

COMPOSE_FILENAMES = frozenset({"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"})

_POSTGRES_IMAGES = frozenset({"postgres", "postgresql", "postgis", "pgvector", "timescaledb", "timescaledb-ha"})
_REDIS_IMAGES = frozenset({"redis", "redis-stack", "redis-stack-server", "valkey", "keydb"})
_MONGO_IMAGES = frozenset({"mongo", "mongodb-community-server"})

_MYSQL_IMAGES = frozenset({"mysql", "mysql-server", "mariadb", "percona", "percona-server"})

# Images a compose file may run that tests talk to: databases, caches, queues, search
# engines and storage emulators. Anything else (reverse proxies, admin UIs, mail catchers,
# the app itself) isn't something a CI job needs as a service container.
_BACKING_IMAGES = (
    _POSTGRES_IMAGES
    | _REDIS_IMAGES
    | _MONGO_IMAGES
    | _MYSQL_IMAGES
    | frozenset(
        {
            "memcached",
            "dragonfly",
            "rabbitmq",
            "activemq",
            "artemis",
            "nats",
            "kafka",
            "cp-kafka",
            "redpanda",
            "zookeeper",
            "cp-zookeeper",
            "elasticsearch",
            "opensearch",
            "solr",
            "meilisearch",
            "typesense",
            "qdrant",
            "weaviate",
            "chroma",
            "minio",
            "azurite",
            "localstack",
            "dynamodb-local",
            "fake-gcs-server",
            "cassandra",
            "scylla",
            "clickhouse",
            "clickhouse-server",
            "cockroach",
            "couchdb",
            "couchbase",
            "neo4j",
            "influxdb",
            "etcd",
            "consul",
            "vault",
        }
    )
)
# Images whose basename alone is ambiguous (``mcr.microsoft.com/mssql/server``).
_BACKING_IMAGE_PATHS = ("mssql/server", "azure-sql-edge", "cosmosdb")


def is_backing_service_image(image: str) -> bool:
    """True when ``image`` is a database, cache, queue or similar service tests connect to."""
    base = _image_basename(image)
    if base in _BACKING_IMAGES:
        return True
    ref = image.strip().lower().split("@", 1)[0].split(":", 1)[0]
    return any(path in ref for path in _BACKING_IMAGE_PATHS)


_NAME_KINDS = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "redis": "redis",
    "mongo": "mongodb",
    "mongodb": "mongodb",
    "mysql": "mysql",
    "mariadb": "mysql",
}

_PG_ENV_KEYS = ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")

_DEFAULT_PORTS = {"postgres": 5432, "redis": 6379, "mongodb": 27017, "mysql": 3306}

# Any one of these lets the MySQL and MariaDB images start.
_MYSQL_ROOT_KEYS = (
    "MYSQL_ROOT_PASSWORD",
    "MYSQL_ALLOW_EMPTY_PASSWORD",
    "MYSQL_RANDOM_ROOT_PASSWORD",
    "MARIADB_ROOT_PASSWORD",
    "MARIADB_ALLOW_EMPTY_ROOT_PASSWORD",
    "MARIADB_RANDOM_ROOT_PASSWORD",
)


def _image_basename(image: str) -> str:
    """Return the repository basename of an image ref, without registry, tag or digest."""
    ref = image.strip().lower().split("@", 1)[0]
    last = ref.rsplit("/", 1)[-1]
    return last.split(":", 1)[0]


def service_kind(svc: ServiceRequirement) -> str | None:
    """Classify a service as 'postgres', 'redis' or 'mongodb', or None if unknown."""
    base = _image_basename(svc.image or "")
    if base in _POSTGRES_IMAGES:
        return "postgres"
    if base in _REDIS_IMAGES:
        return "redis"
    if base in _MONGO_IMAGES:
        return "mongodb"
    if base in _MYSQL_IMAGES:
        return "mysql"
    return _NAME_KINDS.get(svc.name.strip().lower())


def is_compose_service(svc: ServiceRequirement) -> bool:
    return PurePosixPath((svc.source_file or "").replace("\\", "/")).name in COMPOSE_FILENAMES


def _merge_compose_into(target: ServiceRequirement, compose: ServiceRequirement) -> None:
    """Adopt the compose service's image and explicit env on an inferred service."""
    target.image = compose.image or target.image
    for key, value in compose.env.items():
        target.env[key] = value


def _dedupe_services(context: ProjectContext) -> None:
    """Collapse services that share a kind and a scope into a single entry."""
    services = context.services
    inferred_by_kind: dict[str, list[ServiceRequirement]] = {}
    for svc in services:
        kind = service_kind(svc)
        if kind and not is_compose_service(svc):
            inferred_by_kind.setdefault(kind, []).append(svc)

    kept: list[ServiceRequirement] = []
    seen: dict[tuple[str, str | None], ServiceRequirement] = {}
    for svc in services:
        kind = service_kind(svc)
        if kind is None:
            kept.append(svc)
            continue

        if is_compose_service(svc) and inferred_by_kind.get(kind):
            # The compose file states which image the user runs locally; keep that,
            # but keep the inferred entries, which carry the canonical name and the
            # package scoping used by monorepo jobs.
            names = []
            for target in inferred_by_kind[kind]:
                _merge_compose_into(target, svc)
                names.append(target.name)
            context.add_explain(
                f"Merged compose service '{svc.name}' ({svc.image}) into inferred "
                f"service '{names[0]}' to avoid duplicate {kind} containers"
            )
            continue

        key = (kind, svc.package_path)
        if key in seen:
            for dirs in svc.consumer_dirs:
                if dirs not in seen[key].consumer_dirs:
                    seen[key].consumer_dirs.append(dirs)
            context.add_explain(
                f"Dropped duplicate {kind} service '{svc.name}'; CI already runs '{seen[key].name}' on the same port"
            )
            continue
        seen[key] = svc
        kept.append(svc)

    context.services = kept


def _ensure_postgres_credentials(context: ProjectContext, indexer: RepoIndexer | None) -> None:
    """Give Postgres services the credentials the official image needs to start."""
    defaults: tuple[str, str, str] | None = None
    for svc in context.services:
        if service_kind(svc) != "postgres":
            continue
        env = svc.env
        if "POSTGRES_PASSWORD_FILE" in env and "POSTGRES_PASSWORD" not in env:
            # Secret files from the local compose setup do not exist on CI runners.
            env.pop("POSTGRES_PASSWORD_FILE")
        if env.get("POSTGRES_PASSWORD") or env.get("POSTGRES_HOST_AUTH_METHOD") == "trust":
            continue
        if "POSTGRES_PASSWORD" in env:
            # The image rejects an empty password just like a missing one.
            env.pop("POSTGRES_PASSWORD")
        if defaults is None:
            defaults = _extract_pg_credentials(context, indexer=indexer)
        for key, value in zip(_PG_ENV_KEYS, defaults, strict=True):
            env.setdefault(key, value)
        context.add_explain(
            f"Added CI credentials to postgres service '{svc.name}' "
            "(POSTGRES_PASSWORD is required for the container to start)"
        )


def _ensure_mysql_credentials(context: ProjectContext) -> None:
    """Give MySQL and MariaDB services the root password setting their images need to start."""
    for svc in context.services:
        if service_kind(svc) != "mysql":
            continue
        if any(svc.env.get(key) for key in _MYSQL_ROOT_KEYS):
            continue
        svc.env["MYSQL_ROOT_PASSWORD"] = "test_password"
        context.add_explain(
            f"Added MYSQL_ROOT_PASSWORD to {svc.name} service (the image doesn't start without a root password setting)"
        )


def _ensure_default_ports(context: ProjectContext) -> None:
    """
    Publish the standard port for known services that declare none.

    Compose services often omit ``ports:`` because containers reach each other
    over the compose network, but on a CI runner tests connect via localhost.
    """
    for svc in context.services:
        kind = service_kind(svc)
        if kind and not svc.ports:
            svc.ports = [_DEFAULT_PORTS[kind]]
            context.add_explain(
                f"Published default port {svc.ports[0]} for {kind} service '{svc.name}' "
                "so tests can reach it on localhost"
            )


def _drop_port_clashes(context: ProjectContext) -> None:
    """
    Keep the first of the services that publish the same port to the same jobs.

    Compose files list alternatives that are started one at a time (hashicorp/vault-action
    has `vault` and `vault-tls`, both on 8200). A CI job starts all its services at once,
    so the second one can't bind the port and the job fails.
    """
    kept: list[ServiceRequirement] = []
    for svc in context.services:
        clash = next(
            (
                other
                for other in kept
                if set(other.ports) & set(svc.ports)
                and other.package_path == svc.package_path
                and (other.consumer_dirs == svc.consumer_dirs or not other.consumer_dirs or not svc.consumer_dirs)
            ),
            None,
        )
        if clash is None:
            kept.append(svc)
            continue
        port = min(set(clash.ports) & set(svc.ports))
        context.add_warning(
            f"Services '{clash.name}' and '{svc.name}' both use port {port}, so CI runs only '{clash.name}'. "
            f"To run '{svc.name}' instead, add '{clash.name}' to [services] exclude in .heurix.toml."
        )
    context.services = kept


def reconcile_services(context: ProjectContext, indexer: RepoIndexer | None = None) -> None:
    """Deduplicate backing services, publish default ports, and fill database credentials."""
    if not context.services:
        return
    _dedupe_services(context)
    _ensure_default_ports(context)
    _drop_port_clashes(context)
    _ensure_postgres_credentials(context, indexer)
    _ensure_mysql_credentials(context)


_VAR_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class _Unresolvable(Exception):
    """A compose variable has no value on a CI runner."""


def _closing_brace(value: str, start: int) -> int:
    """Index of the ``}`` that closes the ``${`` whose body starts at ``start``, or -1."""
    depth = 1
    i = start
    while i < len(value):
        if value.startswith("${", i):
            depth += 1
            i += 2
            continue
        if value[i] == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _resolve_braced(body: str) -> str:
    """Resolve the inside of ``${...}`` as if the variable were unset."""
    m = _VAR_NAME_RE.match(body)
    if not m:
        raise _Unresolvable(body)
    rest = body[m.end() :]
    if not rest:
        raise _Unresolvable(body)
    for op in (":-", "-"):
        if rest.startswith(op):
            return _interpolate(rest[len(op) :])
    for op in (":+", "+"):
        # The alternative value applies only when the variable is set; it isn't on a runner.
        if rest.startswith(op):
            return ""
    # `:?` / `?` make compose stop with an error when the variable is unset; anything else is
    # syntax this resolver doesn't know.
    raise _Unresolvable(body)


def _interpolate(value: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch != "$":
            out.append(ch)
            i += 1
            continue
        if value.startswith("$$", i):
            out.append("$")
            i += 2
            continue
        if value.startswith("${", i):
            end = _closing_brace(value, i + 2)
            if end < 0:
                raise _Unresolvable(value)
            out.append(_resolve_braced(value[i + 2 : end]))
            i = end + 1
            continue
        m = _VAR_NAME_RE.match(value, i + 1)
        if m:
            raise _Unresolvable(m.group(0))
        out.append(ch)
        i += 1
    return "".join(out)


def resolve_compose_value(value: str) -> str | None:
    """
    Resolve a compose value (an environment value, image or port) for use on a CI runner.

    Compose interpolates ``${...}`` anywhere in a value, from the developer's shell
    and ``.env`` file; neither exists on a runner, so every variable counts as unset:

    - ``${VAR:-default}`` and ``${VAR-default}`` resolve to the default (which may
      itself be interpolated).
    - ``${VAR:+alt}`` and ``${VAR+alt}`` resolve to an empty string.
    - ``$$`` is a literal ``$``.
    - ``${VAR}``, ``$VAR``, ``${VAR:?err}`` and ``${VAR?err}`` can't be resolved, so
      the whole value returns None and the caller drops the key.
    """
    try:
        return _interpolate(value.strip())
    except _Unresolvable:
        return None
