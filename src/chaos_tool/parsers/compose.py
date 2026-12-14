"""Docker Compose parser: docker-compose.yml -> SystemMap.

We read the YAML ourselves with PyYAML, so the tool works without Docker and
every fact keeps its line number (D4). The work happens in three steps:

1. **Load + interpolate** - load the YAML with line numbers
   (``yaml_lines``), then replace ``${VAR}`` / ``${VAR:-default}`` / ``$VAR``
   in every string value (D15).
2. **Normalize** - compose allows several spellings of most fields; one small
   ``_norm_*`` function per field turns them into a single shape:

   * ``depends_on``  - list ``[redis]`` or mapping ``{redis: {condition: ...}}``
   * ``ports``       - ``"8080:80"``, ``"127.0.0.1:9229:9229"``, ``"80"``,
                       ranges, ``/udp``, or the long mapping form
   * ``networks``    - list or mapping; services with no networks join ``default``
   * ``volumes``     - named volumes (``db-data:/path``) vs bind mounts (``./dir:/path``)
   * ``environment`` - list ``["A=1"]`` or mapping ``{A: 1}``
   * ``build``       - string or mapping; the context is kept for source hints
3. **Build the graph** - service / network / volume / ``external:host`` nodes
   and ``depends_on`` / ``member_of`` / ``mounts`` / ``exposes`` /
   ``env_reference`` edges, each with ``Evidence`` (file + line).

Not handled (D17): override files, ``extends``, ``include``, several ``-f``
files. ``use_docker=True`` is not implemented yet (D16).
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from chaos_tool.model import (
    Edge,
    EdgeKind,
    Evidence,
    EvidenceSource,
    Node,
    NodeKind,
    SystemMap,
    make_id,
)
from chaos_tool.parsers.yaml_lines import Lines, load_with_lines

log = logging.getLogger(__name__)

DEFAULT_NETWORK = "default"
HOST = "host"


class ComposeError(ValueError):
    """The compose file is invalid or refers to something that does not exist."""


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def parse_compose(
    path: Path,
    *,
    target: str | None = None,
    use_docker: bool = False,
    env: Mapping[str, str] | None = None,
) -> SystemMap:
    """Parse a compose file into a SystemMap.

    Args:
        path: the docker-compose.yml file.
        target: name for the system; defaults to the compose file's folder name.
        use_docker: normalize with ``docker compose config`` (not implemented yet, D16).
        env: variables for ``${VAR}`` interpolation; defaults to ``.env`` next to
            the compose file, overridden by ``os.environ``.

    Raises:
        ComposeError: invalid YAML, or a broken reference (D14).
    """
    path = Path(path)
    if use_docker:
        raise NotImplementedError("--use-docker is not implemented yet (see D16)")

    text = path.read_text(encoding="utf-8")
    try:
        raw, lines = load_with_lines(text)
    except yaml.YAMLError as exc:
        raise ComposeError(f"{path.name}: invalid YAML: {exc}") from exc

    if env is None:
        env = {**read_dotenv(path.parent / ".env"), **os.environ}

    builder = _Builder(
        file=path.name,
        lines=lines,
        env=env,
        target=target or path.resolve().parent.name,
    )
    data = builder.interpolate(raw, ())
    return builder.build(data)


def read_dotenv(path: Path) -> dict[str, str]:
    """Read a ``.env`` file: ``KEY=value`` lines, ``#`` comments, optional quotes."""
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        result[key] = value
    return result


# ---------------------------------------------------------------------------
# Normalizers: one per compose field, each returns a single shape
# ---------------------------------------------------------------------------


def _norm_depends_on(value: Any) -> dict[str, str]:
    """``{service: condition}``. The list form means ``service_started``."""
    if value is None:
        return {}
    if isinstance(value, list):
        return {str(name): "service_started" for name in value}
    if isinstance(value, dict):
        return {
            str(name): str((cfg or {}).get("condition", "service_started"))
            for name, cfg in value.items()
        }
    raise ComposeError(f"depends_on must be a list or a mapping, got {type(value).__name__}")


_PORT_RE = re.compile(r"^(?:\[(?P<ip6>[^\]]+)\]:|(?P<ip4>[^:\[\]]+):(?=[^:]*:))?(?P<rest>.*)$")


def _norm_ports(value: Any) -> list[dict[str, Any]]:
    """List of ``{published, target, host_ip, protocol}`` (one entry per port)."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ComposeError("ports must be a list")
    result: list[dict[str, Any]] = []
    for item in value:
        result.extend(_norm_port(item))
    return result


def _norm_port(item: Any) -> list[dict[str, Any]]:
    if isinstance(item, dict):
        if "target" not in item:
            raise ComposeError(f"port mapping without target: {item}")
        published = item.get("published")
        return _expand_ports(
            None if published in (None, "") else str(published),
            str(item["target"]),
            item.get("host_ip"),
            str(item.get("protocol", "tcp")),
        )

    spec = str(item)
    protocol = "tcp"
    if "/" in spec:
        spec, protocol = spec.rsplit("/", 1)

    match = _PORT_RE.match(spec)
    assert match is not None  # the pattern matches any string
    host_ip = match["ip6"] or match["ip4"]
    parts = match["rest"].split(":")
    if len(parts) == 1:
        published, container = None, parts[0]
    elif len(parts) == 2:
        published, container = parts[0] or None, parts[1]
    else:
        raise ComposeError(f"cannot parse port: {item!r}")
    return _expand_ports(published, container, host_ip, protocol)


def _port_range(text: str) -> list[int]:
    try:
        if "-" in text:
            low, high = (int(p) for p in text.split("-", 1))
            return list(range(low, high + 1))
        return [int(text)]
    except ValueError:
        raise ComposeError(f"bad port number: {text!r}") from None


def _expand_ports(
    published: str | None, container: str, host_ip: str | None, protocol: str
) -> list[dict[str, Any]]:
    """Turn ranges like ``9090-9091:8080-8081`` into one entry per port."""
    targets = _port_range(container)
    if published is None:
        pubs: list[int | None] = [None] * len(targets)
    else:
        pubs = list(_port_range(published))
        if len(pubs) != len(targets):
            if len(targets) == 1:  # "8000-8010:80": any free host port in the range
                pubs = [None]
            else:
                raise ComposeError(f"port ranges differ in size: {published}:{container}")
    return [
        {"published": p, "target": t, "host_ip": host_ip, "protocol": protocol}
        for p, t in zip(pubs, targets, strict=True)
    ]


def _norm_networks(value: Any) -> dict[str, dict[str, Any]]:
    """``{network: config}``. No networks means the ``default`` network."""
    if value is None:
        return {DEFAULT_NETWORK: {}}
    if isinstance(value, list):
        return {str(name): {} for name in value}
    if isinstance(value, dict):
        return {str(name): dict(cfg or {}) for name, cfg in value.items()}
    raise ComposeError("networks must be a list or a mapping")


def _is_bind_source(source: str) -> bool:
    """Bind mounts are paths; named volumes are plain names (no ``/``)."""
    return source.startswith((".", "/", "~", "$")) or "/" in source or "\\" in source


def _norm_volumes(value: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split into ``(named, binds)``.

    named: ``{index, source, target, read_only}``; binds: ``{index, source, target}``.
    Anonymous volumes (only a container path) and tmpfs are skipped.
    """
    if value is None:
        return [], []
    if not isinstance(value, list):
        raise ComposeError("volumes must be a list")
    named: list[dict[str, Any]] = []
    binds: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if isinstance(item, dict):
            kind = item.get("type", "volume")
            source = item.get("source")
            target = item.get("target")
            read_only = bool(item.get("read_only", False))
            if kind == "bind" and source:
                binds.append({"index": index, "source": str(source), "target": target})
            elif kind == "volume" and source:
                named.append(
                    {
                        "index": index,
                        "source": str(source),
                        "target": target,
                        "read_only": read_only,
                    }
                )
            continue

        parts = str(item).split(":")
        if len(parts) == 1:
            continue  # anonymous volume
        source, target = parts[0], parts[1]
        mode = parts[2] if len(parts) > 2 else ""
        if _is_bind_source(source):
            binds.append({"index": index, "source": source, "target": target})
        else:
            read_only = "ro" in mode.split(",")
            named.append(
                {"index": index, "source": source, "target": target, "read_only": read_only}
            )
    return named, binds


def _env_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _norm_environment(value: Any, env: Mapping[str, str]) -> dict[str, str | None]:
    """``{VAR: value}``. A bare ``VAR`` takes its value from the environment."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return {str(k): _env_value(v) for k, v in value.items()}
    if isinstance(value, list):
        result: dict[str, str | None] = {}
        for item in value:
            text = str(item)
            if "=" in text:
                key, val = text.split("=", 1)
                result[key] = val
            else:
                result[text] = env.get(text)
        return result
    raise ComposeError("environment must be a list or a mapping")


def _norm_build_context(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return str(value.get("context", "."))
    raise ComposeError("build must be a string or a mapping")


# ---------------------------------------------------------------------------
# Interpolation + graph building
# ---------------------------------------------------------------------------

_VAR_RE = re.compile(
    r"\$(?:(?P<escaped>\$)|\{(?P<braced>[^}]*)\}|(?P<named>[A-Za-z_][A-Za-z0-9_]*))"
)
_BRACED_RE = re.compile(
    r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:(?P<op>:-|-|:\?|\?|:\+|\+)(?P<arg>.*))?$"
)
_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9_-]+")


class _Builder:
    """Holds what every step needs: file name, line table, env, the map."""

    def __init__(self, *, file: str, lines: Lines, env: Mapping[str, str], target: str) -> None:
        self.file = file
        self.lines = lines
        self.env = env
        self.system = SystemMap(target=target, inputs=[file])

    # -- helpers -------------------------------------------------------------

    def evidence(self, detail: str, *path: Any) -> Evidence:
        return Evidence(EvidenceSource.COMPOSE, detail, file=self.file, line=self.lines.get(*path))

    def error(self, message: str, *path: Any) -> ComposeError:
        line = self.lines.get(*path) if path else None
        where = f"{self.file}:{line}" if line else self.file
        return ComposeError(f"{where}: {message}")

    # -- step 1: interpolation -----------------------------------------------

    def interpolate(self, value: Any, path: tuple[Any, ...]) -> Any:
        """Replace variables in every string value (keys are left alone)."""
        if isinstance(value, str):
            return _VAR_RE.sub(lambda m: self._substitute(m, path), value)
        if isinstance(value, dict):
            return {k: self.interpolate(v, (*path, k)) for k, v in value.items()}
        if isinstance(value, list):
            return [self.interpolate(v, (*path, i)) for i, v in enumerate(value)]
        return value

    def _substitute(self, match: re.Match[str], path: tuple[Any, ...]) -> str:
        if match["escaped"]:
            return "$"
        if match["named"]:
            name, op, arg = match["named"], None, ""
        else:
            inner = _BRACED_RE.match(match["braced"])
            if inner is None:
                raise self.error(f"bad variable: {match[0]}", *path)
            name, op, arg = inner["name"], inner["op"], inner["arg"] or ""

        value = self.env.get(name)
        is_set = value is not None
        is_nonempty = bool(value)

        if op == ":-":
            return value if is_nonempty else arg
        if op == "-":
            return value if is_set else arg
        if op in (":?", "?"):
            ok = is_nonempty if op == ":?" else is_set
            if not ok:
                raise self.error(f"required variable {name} is not set: {arg}", *path)
            return value or ""
        if op == ":+":
            return arg if is_nonempty else ""
        if op == "+":
            return arg if is_set else ""
        if not is_set:
            log.warning("%s: variable %s is not set, using an empty string", self.file, name)
            return ""
        return value or ""

    # -- steps 2 + 3: normalize and build ------------------------------------

    def build(self, data: Any) -> SystemMap:
        if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
            raise self.error("no 'services' mapping found")
        services: dict[str, Any] = data["services"]
        declared_networks = data.get("networks") or {}
        declared_volumes = data.get("volumes") or {}

        for name, cfg in declared_networks.items():
            self._add_resource(NodeKind.NETWORK, str(name), cfg, "networks")
        for name, cfg in declared_volumes.items():
            self._add_resource(NodeKind.VOLUME, str(name), cfg, "volumes")

        # All service nodes first, so edges can point to services defined later.
        for name, cfg in services.items():
            self._add_service(str(name), cfg or {})
        for name, cfg in services.items():
            self._add_service_edges(str(name), cfg or {}, declared_networks, declared_volumes)
        return self.system

    def _add_resource(self, kind: NodeKind, name: str, cfg: Any, section: str) -> None:
        cfg = cfg or {}
        attrs: dict[str, Any] = {"external": bool(cfg.get("external", False))}
        if cfg.get("driver"):
            attrs["driver"] = cfg["driver"]
        evidence = [self.evidence(f"{section}: {name}", section, name)]
        self.system.add_node(Node(kind, name, attrs=attrs, evidence=evidence))

    def _add_service(self, name: str, cfg: dict[str, Any]) -> None:
        here = ("services", name)
        attrs: dict[str, Any] = {}
        for key in ("image", "restart", "command", "entrypoint", "healthcheck"):
            if key in cfg:
                attrs[key] = cfg[key]
        context = _norm_build_context(cfg.get("build"))
        if context is not None:
            attrs["build_context"] = context
        if cfg.get("profiles"):
            attrs["profiles"] = [str(p) for p in cfg["profiles"]]
        try:
            ports = _norm_ports(cfg.get("ports"))
            environment = _norm_environment(cfg.get("environment"), self.env)
            _, binds = _norm_volumes(cfg.get("volumes"))
        except ComposeError as exc:
            raise self.error(f"service {name}: {exc}", *here) from None
        if ports:
            attrs["ports"] = ports
        if environment:
            attrs["environment"] = environment
        if binds:
            attrs["bind_mounts"] = [{"source": b["source"], "target": b["target"]} for b in binds]

        self.system.add_node(
            Node(
                NodeKind.SERVICE,
                name,
                attrs=attrs,
                optional=bool(cfg.get("profiles")),
                evidence=[self.evidence(f"service {name}", *here)],
            )
        )

    def _add_service_edges(
        self,
        name: str,
        cfg: dict[str, Any],
        declared_networks: Mapping[str, Any],
        declared_volumes: Mapping[str, Any],
    ) -> None:
        here = ("services", name)
        me = make_id(NodeKind.SERVICE, name)

        # depends_on
        try:
            deps = _norm_depends_on(cfg.get("depends_on"))
        except ComposeError as exc:
            raise self.error(f"service {name}: {exc}", *here, "depends_on") from None
        dep_list = list(cfg.get("depends_on") or [])
        for dep, condition in deps.items():
            key = dep if isinstance(cfg.get("depends_on"), dict) else dep_list.index(dep)
            where = (*here, "depends_on", key)
            if dep not in self._service_names():
                raise self.error(f"service {name} depends on unknown service {dep!r}", *where)
            self.system.add_edge(
                Edge(
                    EdgeKind.DEPENDS_ON,
                    me,
                    make_id(NodeKind.SERVICE, dep),
                    attrs={"condition": condition},
                    evidence=[self.evidence(f"depends_on: {dep} ({condition})", *where)],
                )
            )

        # networks -> member_of
        try:
            networks = _norm_networks(cfg.get("networks"))
        except ComposeError as exc:
            raise self.error(f"service {name}: {exc}", *here, "networks") from None
        net_list = list(cfg.get("networks") or [])
        for net, net_cfg in networks.items():
            if "networks" not in cfg:
                where: tuple[Any, ...] = here
            elif isinstance(cfg["networks"], dict):
                where = (*here, "networks", net)
            else:
                where = (*here, "networks", net_list.index(net))
            if net not in declared_networks:
                if net != DEFAULT_NETWORK:
                    raise self.error(f"service {name} uses undeclared network {net!r}", *where)
                self.system.ensure_node(
                    NodeKind.NETWORK, DEFAULT_NETWORK, attrs={"external": False}
                )
            aliases = [str(a) for a in net_cfg.get("aliases") or []]
            self.system.add_edge(
                Edge(
                    EdgeKind.MEMBER_OF,
                    me,
                    make_id(NodeKind.NETWORK, net),
                    attrs={"aliases": aliases} if aliases else {},
                    evidence=[self.evidence(f"networks: {net}", *where)],
                )
            )

        # named volumes -> mounts
        named, _ = _norm_volumes(cfg.get("volumes"))
        for vol in named:
            where = (*here, "volumes", vol["index"])
            if vol["source"] not in declared_volumes:
                raise self.error(f"service {name} uses undeclared volume {vol['source']!r}", *where)
            self.system.add_edge(
                Edge(
                    EdgeKind.MOUNTS,
                    me,
                    make_id(NodeKind.VOLUME, vol["source"]),
                    attrs={"target": vol["target"], "read_only": vol["read_only"]},
                    evidence=[self.evidence(f"volumes: {vol['source']}:{vol['target']}", *where)],
                )
            )

        # ports -> exposes (one edge per service, all ports in a list, D12)
        ports = self.system.node(me).attrs.get("ports", [])
        if ports:
            host = self.system.ensure_node(NodeKind.EXTERNAL, HOST)
            evidence = [
                self.evidence(f"ports: {raw}", *here, "ports", i)
                for i, raw in enumerate(cfg.get("ports") or [])
            ]
            self.system.add_edge(
                Edge(EdgeKind.EXPOSES, host.id, me, attrs={"ports": ports}, evidence=evidence)
            )

        # environment -> env_reference (whole-token match, D13)
        environment = self.system.node(me).attrs.get("environment", {})
        others = self._service_names() - {name}
        for var in sorted(environment):
            value = environment[var]
            if not value:
                continue
            env_where = (*here, "environment", _env_key(cfg.get("environment"), var))
            tokens = set(_TOKEN_SPLIT_RE.split(value))
            for other in sorted(others & tokens):
                edge_id = f"{EdgeKind.ENV_REFERENCE.value}:{me}->service:{other}"
                first = edge_id not in self.system.edges
                self.system.add_edge(
                    Edge(
                        EdgeKind.ENV_REFERENCE,
                        me,
                        make_id(NodeKind.SERVICE, other),
                        attrs={"variable": var} if first else {},
                        evidence=[self.evidence(f"environment: {var}={value}", *env_where)],
                    )
                )

    def _service_names(self) -> set[str]:
        return {n.name for n in self.system.nodes_of(NodeKind.SERVICE)}


def _env_key(raw: Any, var: str) -> Any:
    """Key path element of ``var`` in the raw environment (name, or list index)."""
    if isinstance(raw, list):
        for index, item in enumerate(raw):
            if str(item).split("=", 1)[0] == var:
                return index
    return var
