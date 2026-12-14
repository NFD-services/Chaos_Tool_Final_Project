"""Unit tests for the compose parser: one small compose file per spelling."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from chaos_tool.model import EdgeKind, NodeKind
from chaos_tool.parsers.compose import ComposeError, parse_compose, read_dotenv


def parse(tmp_path: Path, yaml_text: str, env: dict[str, str] | None = None):
    path = tmp_path / "docker-compose.yml"
    path.write_text(textwrap.dedent(yaml_text))
    return parse_compose(path, target="t", env=env if env is not None else {})


# -- depends_on --------------------------------------------------------------


def test_depends_on_list_form_defaults_to_service_started(tmp_path):
    system = parse(
        tmp_path,
        """
        services:
          app: {image: a, depends_on: [db]}
          db: {image: b}
    """,
    )
    (edge,) = system.edges_of(EdgeKind.DEPENDS_ON)
    assert (edge.source, edge.target) == ("service:app", "service:db")
    assert edge.attrs == {"condition": "service_started"}


def test_depends_on_mapping_keeps_condition_and_line(tmp_path):
    system = parse(
        tmp_path,
        """
        services:
          app:
            image: a
            depends_on:
              db:
                condition: service_healthy
          db: {image: b}
    """,
    )
    (edge,) = system.edges_of(EdgeKind.DEPENDS_ON)
    assert edge.attrs == {"condition": "service_healthy"}
    assert edge.evidence[0].line == 6
    assert edge.evidence[0].file == "docker-compose.yml"


def test_depends_on_unknown_service_is_an_error(tmp_path):
    with pytest.raises(ComposeError, match=r"docker-compose.yml:5: .*unknown service 'nope'"):
        parse(
            tmp_path,
            """
            services:
              app:
                depends_on:
                  - nope
        """,
        )


# -- ports -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ('"8080:80"', [(8080, 80, None, "tcp")]),
        ('"80"', [(None, 80, None, "tcp")]),
        ("80", [(None, 80, None, "tcp")]),
        ('"127.0.0.1:9229:9229"', [(9229, 9229, "127.0.0.1", "tcp")]),
        ('"127.0.0.1::80"', [(None, 80, "127.0.0.1", "tcp")]),
        ('"[::1]:8080:80"', [(8080, 80, "::1", "tcp")]),
        ('"53:53/udp"', [(53, 53, None, "udp")]),
        ('"9090-9091:8080-8081"', [(9090, 8080, None, "tcp"), (9091, 8081, None, "tcp")]),
        (
            "{target: 80, published: '8080', host_ip: 0.0.0.0, protocol: tcp}",
            [(8080, 80, "0.0.0.0", "tcp")],
        ),
    ],
)
def test_port_spellings(tmp_path, spec, expected):
    system = parse(
        tmp_path,
        f"""
        services:
          app:
            image: a
            ports:
              - {spec}
    """,
    )
    ports = system.node("service:app").attrs["ports"]
    assert [(p["published"], p["target"], p["host_ip"], p["protocol"]) for p in ports] == expected


def test_several_ports_share_one_exposes_edge(tmp_path):
    system = parse(
        tmp_path,
        """
        services:
          app:
            image: a
            ports: ["8081:80", "127.0.0.1:9229:9229"]
    """,
    )
    (edge,) = system.edges_of(EdgeKind.EXPOSES)
    assert (edge.source, edge.target) == ("external:host", "service:app")
    assert [p["published"] for p in edge.attrs["ports"]] == [8081, 9229]
    assert len(edge.evidence) == 2


def test_no_ports_means_no_host_node(tmp_path):
    system = parse(tmp_path, "services:\n  app: {image: a}\n")
    assert system.nodes_of(NodeKind.EXTERNAL) == []


# -- networks ----------------------------------------------------------------


def test_no_networks_joins_default(tmp_path):
    system = parse(tmp_path, "services:\n  app: {image: a}\n")
    assert [n.name for n in system.nodes_of(NodeKind.NETWORK)] == ["default"]
    (edge,) = system.edges_of(EdgeKind.MEMBER_OF)
    assert edge.target == "network:default"


def test_networks_mapping_form_keeps_aliases(tmp_path):
    system = parse(
        tmp_path,
        """
        services:
          app:
            image: a
            networks:
              back:
                aliases: [api]
        networks:
          back:
            driver: bridge
    """,
    )
    (edge,) = system.edges_of(EdgeKind.MEMBER_OF)
    assert edge.attrs == {"aliases": ["api"]}
    assert system.node("network:back").attrs == {"external": False, "driver": "bridge"}


def test_undeclared_network_is_an_error(tmp_path):
    with pytest.raises(ComposeError, match="undeclared network 'back'"):
        parse(tmp_path, "services:\n  app:\n    networks: [back]\n")


# -- volumes -----------------------------------------------------------------


def test_named_volume_vs_bind_mount(tmp_path):
    system = parse(
        tmp_path,
        """
        services:
          db:
            image: p
            volumes:
              - "db-data:/var/lib/data:ro"
              - "./init:/docker-entrypoint"
              - /anonymous
              - type: bind
                source: /etc/conf
                target: /conf
        volumes:
          db-data:
    """,
    )
    (edge,) = system.edges_of(EdgeKind.MOUNTS)
    assert edge.target == "volume:db-data"
    assert edge.attrs == {"target": "/var/lib/data", "read_only": True}
    assert system.node("service:db").attrs["bind_mounts"] == [
        {"source": "./init", "target": "/docker-entrypoint"},
        {"source": "/etc/conf", "target": "/conf"},
    ]


def test_undeclared_volume_is_an_error(tmp_path):
    with pytest.raises(ComposeError, match="undeclared volume 'data'"):
        parse(tmp_path, "services:\n  app:\n    volumes: ['data:/d']\n")


# -- environment + env_reference ---------------------------------------------


def test_environment_list_and_mapping_forms(tmp_path):
    system = parse(
        tmp_path,
        """
        services:
          a:
            environment: ["X=1", "FROM_SHELL"]
          b:
            environment: {Y: 2, FLAG: true, EMPTY: null}
        """,
        env={"FROM_SHELL": "hi"},
    )
    assert system.node("service:a").attrs["environment"] == {"X": "1", "FROM_SHELL": "hi"}
    assert system.node("service:b").attrs["environment"] == {
        "Y": "2",
        "FLAG": "true",
        "EMPTY": None,
    }


def test_env_reference_whole_token_match(tmp_path):
    system = parse(
        tmp_path,
        """
        services:
          app:
            environment:
              - DATABASE_URL=postgres://user@db:5432/app
              - OTHER=mongodb
          db: {image: p}
    """,
    )
    (edge,) = system.edges_of(EdgeKind.ENV_REFERENCE)
    assert (edge.source, edge.target) == ("service:app", "service:db")
    assert edge.attrs == {"variable": "DATABASE_URL"}
    assert edge.evidence[0].line == 5


# -- interpolation -----------------------------------------------------------


def test_interpolation_forms(tmp_path):
    system = parse(
        tmp_path,
        """
        services:
          app:
            image: "${IMG}:${TAG:-latest}"
            environment:
              A: "${MISSING}"
              B: "$$literal"
              C: "$IMG"
              D: "${SET:+yes}"
        """,
        env={"IMG": "nginx", "SET": "1"},
    )
    attrs = system.node("service:app").attrs
    assert attrs["image"] == "nginx:latest"
    assert attrs["environment"] == {"A": "", "B": "$literal", "C": "nginx", "D": "yes"}


def test_required_variable(tmp_path):
    with pytest.raises(ComposeError, match="TAG is not set: need a tag"):
        parse(tmp_path, 'services:\n  app:\n    image: "x:${TAG:?need a tag}"\n')


def test_dotenv_is_used_and_environment_wins(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text('# comment\nTAG="1.0"\nIMG=fromfile\n')
    assert read_dotenv(tmp_path / ".env") == {"TAG": "1.0", "IMG": "fromfile"}
    monkeypatch.setenv("IMG", "fromshell")
    path = tmp_path / "docker-compose.yml"
    path.write_text('services:\n  app:\n    image: "${IMG}:${TAG}"\n')
    system = parse_compose(path)
    assert system.node("service:app").attrs["image"] == "fromshell:1.0"


# -- other service attrs -----------------------------------------------------


def test_profiles_build_and_target_name(tmp_path):
    path = tmp_path / "docker-compose.yml"
    path.write_text(
        textwrap.dedent("""
        services:
          seed:
            build: {context: ./seed-data, target: dev}
            profiles: [seed]
          vote:
            build: ./vote
        """)
    )
    system = parse_compose(path, env={})
    assert system.target == tmp_path.name
    seed = system.node("service:seed")
    assert seed.optional is True
    assert seed.attrs["profiles"] == ["seed"]
    assert seed.attrs["build_context"] == "./seed-data"
    assert system.node("service:vote").attrs["build_context"] == "./vote"
    assert system.node("service:vote").optional is False


# -- errors / not implemented ------------------------------------------------


def test_invalid_yaml(tmp_path):
    with pytest.raises(ComposeError, match="invalid YAML"):
        parse(tmp_path, "services: [unclosed\n")


def test_missing_services(tmp_path):
    with pytest.raises(ComposeError, match="no 'services'"):
        parse(tmp_path, "version: '3'\n")


def test_use_docker_not_implemented_yet(tmp_path):
    path = tmp_path / "docker-compose.yml"
    path.write_text("services: {}\n")
    with pytest.raises(NotImplementedError, match="D16"):
        parse_compose(path, use_docker=True)


def test_output_is_deterministic():
    fixture = Path(__file__).parent / "fixtures" / "voting" / "docker-compose.yml"
    first = parse_compose(fixture, target="voting", env={}).to_dict()
    second = parse_compose(fixture, target="voting", env={}).to_dict()
    assert first == second
