"""Tests for the graph metrics (Stage 4)."""

from __future__ import annotations

from pathlib import Path

import pytest

from chaos_tool.analyzers.graph_metrics import compute_metrics, to_networkx
from chaos_tool.model import Edge, EdgeKind, ModelError, Node, NodeKind, SystemMap
from chaos_tool.parsers.compose import parse_compose

FIXTURE = Path(__file__).parent / "fixtures" / "voting" / "docker-compose.yml"


def svc(name: str) -> str:
    return f"service:{name}"


def make_map(services: list[str], edges: list[tuple[EdgeKind, str, str]]) -> SystemMap:
    system = SystemMap(target="t")
    for name in services:
        system.add_node(Node(NodeKind.SERVICE, name))
    for kind, source, target in edges:
        for end in (source, target):
            k, n = end.split(":", 1)
            system.ensure_node(NodeKind(k), n)
        system.add_edge(Edge(kind, source, target))
    return system


def metrics(system: SystemMap, name: str) -> dict:
    return system.node(svc(name)).attrs["metrics"]


@pytest.fixture
def voting() -> SystemMap:
    system = parse_compose(FIXTURE, target="voting", env={})
    compute_metrics(system)
    return system


# -- voting app (values agreed in the Stage 4 discussion) ---------------------


def test_voting_startup_levels(voting):
    levels = {
        n.name: n.attrs["metrics"]["startup_order"] for n in voting.nodes_of(NodeKind.SERVICE)
    }
    assert levels == {"db": 0, "redis": 0, "result": 1, "vote": 1, "worker": 1, "seed": 2}


def test_voting_blast_radius_and_fan(voting):
    assert metrics(voting, "redis")["blast_radius"] == [svc("seed"), svc("vote"), svc("worker")]
    assert metrics(voting, "db")["blast_radius"] == [svc("result"), svc("worker")]
    assert metrics(voting, "worker")["blast_radius"] == []
    fan = {
        n.name: (n.attrs["metrics"]["fan_in"], n.attrs["metrics"]["fan_out"])
        for n in voting.nodes_of(NodeKind.SERVICE)
    }
    assert fan == {
        "redis": (2, 0),
        "db": (2, 0),
        "vote": (1, 1),
        "worker": (0, 2),
        "result": (0, 1),
        "seed": (0, 1),
    }


def test_voting_bridges_entry_points_and_reach(voting):
    for name in ("vote", "result"):
        assert metrics(voting, name)["is_bridge"] is True
        assert metrics(voting, name)["is_entry_point"] is True
    for name in ("worker", "redis", "db", "seed"):
        assert metrics(voting, name)["is_bridge"] is False
        assert metrics(voting, name)["is_entry_point"] is False
    assert metrics(voting, "vote")["reachable"] == [
        svc("db"),
        svc("redis"),
        svc("result"),
        svc("seed"),
        svc("worker"),
    ]
    assert metrics(voting, "db")["reachable"] == [
        svc("redis"),
        svc("result"),
        svc("vote"),
        svc("worker"),
    ]
    assert metrics(voting, "seed")["reachable"] == [svc("result"), svc("vote")]


def test_only_services_get_metrics(voting):
    for node in voting.nodes.values():
        assert ("metrics" in node.attrs) == (node.kind == NodeKind.SERVICE)


# -- small hand-built maps ----------------------------------------------------


def test_cycle_is_an_error():
    system = make_map(
        ["a", "b"],
        [(EdgeKind.DEPENDS_ON, svc("a"), svc("b")), (EdgeKind.DEPENDS_ON, svc("b"), svc("a"))],
    )
    with pytest.raises(ModelError, match="depends_on cycle"):
        compute_metrics(system)


def test_level_is_one_more_than_deepest_dependency():
    # a -> b -> c and a -> c: a waits for b, so a is level 2, not 1
    system = make_map(
        ["a", "b", "c"],
        [
            (EdgeKind.DEPENDS_ON, svc("a"), svc("b")),
            (EdgeKind.DEPENDS_ON, svc("b"), svc("c")),
            (EdgeKind.DEPENDS_ON, svc("a"), svc("c")),
        ],
    )
    compute_metrics(system)
    assert [metrics(system, n)["startup_order"] for n in "cba"] == [0, 1, 2]


def test_env_and_code_references_count_for_blast_radius_not_startup():
    system = make_map(
        ["app", "db", "cache"],
        [
            (EdgeKind.ENV_REFERENCE, svc("app"), svc("db")),
            (EdgeKind.DEPENDS_ON, svc("app"), svc("db")),  # same pair twice: fan counts once
            (EdgeKind.CODE_REFERENCE, svc("app"), svc("cache")),
        ],
    )
    compute_metrics(system)
    assert metrics(system, "db")["blast_radius"] == [svc("app")]
    assert metrics(system, "cache")["blast_radius"] == [svc("app")]
    assert metrics(system, "app")["fan_out"] == 2
    assert metrics(system, "db")["fan_in"] == 1
    assert metrics(system, "cache")["startup_order"] == 0  # code_reference is not startup
    assert metrics(system, "app")["startup_order"] == 1


def test_service_without_networks_or_edges():
    system = make_map(["lonely"], [])
    compute_metrics(system)
    assert metrics(system, "lonely") == {
        "startup_order": 0,
        "blast_radius": [],
        "fan_in": 0,
        "fan_out": 0,
        "is_bridge": False,
        "is_entry_point": False,
        "reachable": [],
    }


def test_optional_services_are_included():
    system = make_map(["app"], [])
    system.add_node(Node(NodeKind.SERVICE, "seed", optional=True))
    system.add_edge(Edge(EdgeKind.DEPENDS_ON, svc("seed"), svc("app")))
    compute_metrics(system)
    assert metrics(system, "app")["blast_radius"] == [svc("seed")]
    assert metrics(system, "seed")["startup_order"] == 1


def test_to_networkx_filters_kinds():
    system = make_map(
        ["a", "b"],
        [
            (EdgeKind.DEPENDS_ON, svc("a"), svc("b")),
            (EdgeKind.MEMBER_OF, svc("a"), "network:n"),
        ],
    )
    full = to_networkx(system)
    assert full.number_of_nodes() == 3 and full.number_of_edges() == 2
    only = to_networkx(system, {EdgeKind.DEPENDS_ON})
    assert only.number_of_nodes() == 3 and list(only.edges(keys=True)) == [
        (svc("a"), svc("b"), "depends_on")
    ]
