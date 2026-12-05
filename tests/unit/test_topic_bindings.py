"""Exercise the supported literal-to-wildcard topic binding audit."""

import pickle
from dataclasses import replace

import pytest
from tests.shared.parser_fixtures import _binding, _exchange, _queue, _response, _vhost

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.topology import EdgeKind, NodeId, NodeKind, RedundantTopicBinding, TopologyEdge

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("literal", "pattern", "matches"),
    [
        ("", "#", True),
        ("", "*", False),
        ("orders", "orders.#", True),
        ("orders.created", "orders.#", True),
        ("orders.created", "orders.*", True),
        ("orders", "orders.*", False),
        ("orders.eu.created", "orders.*", False),
        ("orders.#label", "orders.*", True),
        ("orders.*label", "orders.#", True),
        ("orders.created", "orders.*created", False),
        ("orders.created", "orders.created#", False),
        ("orders.*", "orders.#", False),
    ],
)
def test_topic_binding_patterns(literal: str, pattern: str, matches: bool) -> None:
    auditor = ClusterAuditor(
        _response(vhosts=[_vhost("v")], bindings=[_binding("amq.topic", "worker", key) for key in (literal, pattern)])
    )
    findings = auditor.redundant_topic_bindings()

    if matches:
        (finding,) = findings
        assert (finding.literal_binding.routing_key, finding.wildcard_binding.routing_key) == (literal, pattern)
    else:
        assert findings == ()


@pytest.mark.parametrize("source_type", [None, "direct", "fanout", "headers", "x-jms-topic"])
def test_source_requires_builtin_topic_type(source_type: str | None) -> None:
    exchanges = [] if source_type is None else [_exchange("events", "v", type_=source_type)]
    auditor = ClusterAuditor(
        _response(exchanges=exchanges, bindings=[_binding("events", "worker", key) for key in ("orders", "#")])
    )

    assert auditor.redundant_topic_bindings() == ()


@pytest.mark.parametrize(
    ("source", "destination", "vhost", "destination_type"),
    [
        ("other", "shared", "v", "queue"),
        ("events", "other", "v", "queue"),
        ("events", "shared", "other", "queue"),
        ("events", "shared", "v", "exchange"),
    ],
)
def test_pair_requires_the_same_endpoints(source: str, destination: str, vhost: str, destination_type: str) -> None:
    auditor = ClusterAuditor(
        _response(
            vhosts=[_vhost("v"), _vhost("other")],
            exchanges=[
                _exchange("events", "v", type_="topic"),
                _exchange("shared", "v"),
                _exchange(source, vhost, type_="topic"),
            ],
            queues=[_queue("shared", "v")],
            bindings=[
                _binding("events", "shared", "orders"),
                _binding(source, destination, "#", vhost=vhost, destination_type=destination_type),
            ],
        )
    )

    assert auditor.redundant_topic_bindings() == ()


@pytest.mark.parametrize(
    ("literal_arguments", "wildcard_arguments"),
    [(None, {}), ({}, None), ({"custom": None}, {}), ({}, {"custom": None}), ({}, {})],
)
def test_both_argument_maps_must_be_captured_empty(
    literal_arguments: dict[str, object] | None, wildcard_arguments: dict[str, object] | None
) -> None:
    rows = []
    for key, arguments in (("orders", literal_arguments), ("#", wildcard_arguments)):
        row = _binding("amq.topic", "worker", key, arguments=arguments)
        if arguments is None:
            del row["arguments"]
        rows.append(row)
    auditor = ClusterAuditor(_response(vhosts=[_vhost("v")], bindings=rows))

    assert bool(auditor.redundant_topic_bindings()) is (literal_arguments == wildcard_arguments == {})


def test_graph_transfer_preserves_evidence_and_distinguishes_empty_and_missing_keys() -> None:
    auditor = ClusterAuditor(
        _response(vhosts=[_vhost("v")], bindings=[_binding("amq.topic", "worker", key) for key in ("", "#")])
    )
    findings = auditor.redundant_topic_bindings()
    (finding,) = findings
    assert finding.literal_binding.routing_key == ""
    assert auditor.audit().redundant_topic_bindings == findings
    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert restored.redundant_topic_bindings() == findings
    assert restored.audit().redundant_topic_bindings == findings

    missing = replace(finding.literal_binding, routing_key=None)
    topology = replace(auditor.topology, edges=auditor.topology.edges | {missing})
    assert ClusterAuditor.from_topology(topology).redundant_topic_bindings() == findings

    uncaptured = frozenset(
        TopologyEdge(edge.source, edge.target, edge.kind, edge.routing_key) for edge in auditor.topology.edges
    )
    assert uncaptured == auditor.topology.edges
    topology = replace(auditor.topology, edges=uncaptured)
    assert topology != auditor.topology
    assert ClusterAuditor.from_topology(topology).redundant_topic_bindings() == ()


def test_results_keep_complete_binding_identities_in_canonical_order() -> None:
    cluster_id = "cluster"
    vhost = "v"
    origin = NodeId(vhost, "events", NodeKind.EXCHANGE, cluster_id)
    exchange = NodeId(vhost, "shared", NodeKind.EXCHANGE, cluster_id)
    queue = NodeId(vhost, "shared", NodeKind.QUEUE, cluster_id)
    auditor = ClusterAuditor(
        _response(
            global_parameters=[{"name": "internal_cluster_id", "value": cluster_id}],
            vhosts=[_vhost(vhost)],
            exchanges=[_exchange(origin.name, vhost, type_="topic"), _exchange(exchange.name, vhost)],
            queues=[_queue(queue.name, vhost)],
            bindings=[
                _binding(origin.name, target.name, key, vhost=vhost, destination_type=target.kind.value)
                for target in (queue, exchange)
                for key in ("orders.updated", "orders.created", "orders.*", "#")
            ],
        )
    )

    assert auditor.redundant_topic_bindings() == tuple(
        RedundantTopicBinding(
            TopologyEdge(origin, target, EdgeKind.BINDING, literal),
            TopologyEdge(origin, target, EdgeKind.BINDING, wildcard),
        )
        for target in (exchange, queue)
        for literal in ("orders.created", "orders.updated")
        for wildcard in ("#", "orders.*")
    )
