"""Graph metrics computed with networkx.

Results are stored on each service node under ``attrs["metrics"]``:

* ``startup_order``  - startup *level* from the ``depends_on`` edges (D18):
                       0 = depends on nothing, otherwise 1 + the deepest
                       dependency's level. Services on the same level may
                       start together; our Execute stage must not start
                       level N+1 before every level-N service is up. A cycle
                       raises ``ModelError``.
* ``blast_radius``   - services that rely on this one, directly or
                       transitively: what breaks if it goes down (D19)
* ``fan_in``         - number of services that rely on this one directly (D20)
* ``fan_out``        - number of services this one relies on directly (D20)
* ``is_bridge``      - member of more than one network
* ``is_entry_point`` - has an ``exposes`` edge from the outside world
* ``reachable``      - services it can reach because they share a network

"Relies on" means a ``depends_on``, ``env_reference`` or ``code_reference``
edge. All lists are sorted so the JSON output is deterministic. Optional
services (compose profiles) are included like any other service.
"""

from __future__ import annotations

from collections import defaultdict

import networkx as nx

from chaos_tool.model import EdgeKind, ModelError, NodeKind, SystemMap

#: Edge kinds meaning "the source needs the target to work".
RELIES_ON: frozenset[EdgeKind] = frozenset(
    {EdgeKind.DEPENDS_ON, EdgeKind.ENV_REFERENCE, EdgeKind.CODE_REFERENCE}
)


def to_networkx(system: SystemMap, kinds: set[EdgeKind] | None = None) -> nx.MultiDiGraph:
    """Build a networkx MultiDiGraph of the map, optionally only some edge kinds.

    Every node is included (even with no edges). Node attributes: ``kind``,
    ``name``, ``optional``. Edges are keyed by their kind, e.g. ``"depends_on"``.
    """
    graph = nx.MultiDiGraph()
    for node in system.nodes.values():
        graph.add_node(node.id, kind=node.kind, name=node.name, optional=node.optional)
    for edge in system.edges.values():
        if kinds is None or edge.kind in kinds:
            graph.add_edge(edge.source, edge.target, key=edge.kind.value, kind=edge.kind)
    return graph


def _service_graph(system: SystemMap, kinds: set[EdgeKind] | frozenset[EdgeKind]) -> nx.DiGraph:
    """Simple directed graph of services only, with the given edge kinds."""
    services = [n.id for n in system.nodes_of(NodeKind.SERVICE)]
    graph = nx.DiGraph(to_networkx(system, set(kinds)).subgraph(services))
    graph.add_nodes_from(services)
    return graph


def startup_levels(system: SystemMap) -> dict[str, int]:
    """Startup level of every service (see the module docstring)."""
    graph = _service_graph(system, {EdgeKind.DEPENDS_ON})
    try:
        cycle = nx.find_cycle(graph)
    except nx.NetworkXNoCycle:
        cycle = None
    if cycle:
        path = " -> ".join([u for u, _ in cycle] + [cycle[0][0]])
        raise ModelError(f"depends_on cycle: {path}")

    # Edges point client -> server, so reverse them: a service's generation
    # then comes after every service it depends on.
    levels: dict[str, int] = {}
    for level, generation in enumerate(nx.topological_generations(graph.reverse())):
        for node_id in generation:
            levels[node_id] = level
    return levels


def network_peers(system: SystemMap) -> dict[str, list[str]]:
    """For every service, the other services sharing at least one network."""
    members: dict[str, set[str]] = defaultdict(set)
    for edge in system.edges_of(EdgeKind.MEMBER_OF):
        members[edge.target].add(edge.source)
    peers: dict[str, set[str]] = {n.id: set() for n in system.nodes_of(NodeKind.SERVICE)}
    for group in members.values():
        for service in group:
            peers[service] |= group - {service}
    return {service: sorted(others) for service, others in peers.items()}


def compute_metrics(system: SystemMap) -> None:
    """Compute all metrics and store them on the service nodes in place."""
    levels = startup_levels(system)
    relies = _service_graph(system, RELIES_ON)
    peers = network_peers(system)
    entry_points = {e.target for e in system.edges_of(EdgeKind.EXPOSES)}
    network_count: dict[str, int] = defaultdict(int)
    for edge in system.edges_of(EdgeKind.MEMBER_OF):
        network_count[edge.source] += 1

    for node in system.nodes_of(NodeKind.SERVICE):
        node.attrs["metrics"] = {
            "startup_order": levels[node.id],
            # ancestors in a client -> server graph = everyone who relies on it
            "blast_radius": sorted(nx.ancestors(relies, node.id)),
            "fan_in": relies.in_degree(node.id),
            "fan_out": relies.out_degree(node.id),
            "is_bridge": network_count[node.id] > 1,
            "is_entry_point": node.id in entry_points,
            "reachable": peers[node.id],
        }
