"""Check captured binding flags independently of the queue declaration rule."""

import pickle
from dataclasses import replace
from typing import cast

import pytest
from tests.shared.parser_fixtures import _binding, _exchange, _observed_queue, _queue, _response, _shovel_param, _vhost

from rabbitmq_management_sdk import ClusterAuditor, TopologyAnalysisError
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse
from rabbitmq_management_sdk.topology import (
    BindingDurability,
    BindingDurabilityKind,
    EdgeKind,
    NodeId,
    NodeKind,
    QueueDeclarationCompatibility,
    QueueDeclarationStatus,
    TopicBindingCompatibilityStatus,
    edge_sort_key,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("target_kind", ["queue", "exchange"])
@pytest.mark.parametrize(
    ("key", "count"),
    [
        ("", 0),
        ("a.*.c#", 0),
        ("a.#", 1),
        ("a.#.b.#", 2),
        ("a.#.b.#.c#", 2),
        ("a.#..#", 2),
        ("a.#.b.#.#", 3),
        ("#.#.#", 3),
    ],
)
def test_topic_binding_counts_only_standalone_hash_words(key: str, count: int, target_kind: str) -> None:
    auditor = ClusterAuditor(
        _response(
            rabbitmq_version="4.2.9",
            exchanges=[_exchange("entry", "v", "topic")],
            bindings=[_binding("entry", "missing", key, destination_type=target_kind)],
        )
    )
    report = auditor.topic_binding_compatibility()
    assert report.target_verified and report.limit == 2 and report.bindings_captured
    assert report.target_version == "4.4.2" and report.captured_broker_versions == ("4.2.9",)
    (finding,) = report.bindings
    assert finding.binding is auditor.dangling_edges()[0]
    assert finding.binding.target.kind.value == target_kind
    assert finding.routing_key == key and finding.hash_wildcard_count == count and finding.limit == 2
    expected = (
        TopicBindingCompatibilityStatus.EXCEEDS_LIMIT if count == 3 else TopicBindingCompatibilityStatus.WITHIN_LIMIT
    )
    assert finding.status is expected


@pytest.mark.parametrize(
    ("target", "verified", "limit", "status"),
    [
        ("4.2.9", True, None, TopicBindingCompatibilityStatus.WITHIN_LIMIT),
        ("4.3.4", True, None, TopicBindingCompatibilityStatus.WITHIN_LIMIT),
        ("4.3.5", True, 2, TopicBindingCompatibilityStatus.EXCEEDS_LIMIT),
        ("4.3.9", True, 2, TopicBindingCompatibilityStatus.EXCEEDS_LIMIT),
        ("4.4.1", True, 2, TopicBindingCompatibilityStatus.EXCEEDS_LIMIT),
        ("4.4.2", True, 2, TopicBindingCompatibilityStatus.EXCEEDS_LIMIT),
        ("4.3.10", False, None, TopicBindingCompatibilityStatus.TARGET_UNVERIFIED),
        ("4.4.2-rc.1", False, None, TopicBindingCompatibilityStatus.TARGET_UNVERIFIED),
    ],
)
def test_topic_binding_target_is_independent_of_capture_and_patch_boundary(
    target: str, verified: bool, limit: int | None, status: TopicBindingCompatibilityStatus
) -> None:
    auditor = ClusterAuditor(
        _response(
            rabbitmq_version="4.2.9",
            exchanges=[_exchange("entry", "v", "topic")],
            bindings=[_binding("entry", "work", "#.#.#")],
        )
    )
    report = auditor.topic_binding_compatibility(target_version=target)
    assert report.target_verified is verified and report.target_version == target
    assert report.captured_broker_versions == ("4.2.9",)
    (finding,) = report.bindings
    assert finding.target_version == target and finding.limit == report.limit == limit
    assert finding.status is status
    assert report.incompatible_bindings == (
        (finding,) if status is TopicBindingCompatibilityStatus.EXCEEDS_LIMIT else ()
    )
    assert report.indeterminate_bindings == (() if verified else (finding,))


def test_topic_binding_report_keeps_parallel_bindings_and_unconfirmed_sources() -> None:
    auditor = ClusterAuditor(
        _response(
            exchanges=[_exchange("topic", "v", "topic"), _exchange("direct", "v"), _exchange("disputed", "v", "topic")],
            bindings=[
                _binding("topic", "work", "#.#.#", arguments={"parallel": 1}),
                _binding("topic", "work", "#.#.#", arguments={"parallel": 2}),
                _binding("missing-source", "work", "#.#.#"),
                _binding("direct", "work", "#.#.#"),
                _binding("disputed", "work", "#.#.#"),
            ],
        ),
        queues=[],
        exchanges=[ExchangeResponse.model_validate(_exchange("disputed", "v"))],
    )
    report = auditor.topic_binding_compatibility()
    assert tuple(row.binding for row in report.bindings) == tuple(
        sorted(
            (edge for edge in auditor.topology.edges if edge.source.name != "direct"),
            key=edge_sort_key,
        )
    )
    assert {row.binding.arguments for row in report.incompatible_bindings} == {'{"parallel": 1}', '{"parallel": 2}'}
    assert {row.binding.source.name for row in report.indeterminate_bindings} == {"missing-source", "disputed"}
    assert all(
        row.status is TopicBindingCompatibilityStatus.SOURCE_TYPE_UNKNOWN
        and row.limit is None
        and row.hash_wildcard_count == 3
        for row in report.indeterminate_bindings
    )


def test_topic_binding_aggregate_parity_graph_transfer_and_existing_findings() -> None:
    auditor = ClusterAuditor(
        _response(
            exchanges=[_exchange("topic", "v", "topic"), _exchange("relay", "v")],
            queues=[{**_queue("work", "v", **{"x-queue-type": "classic"}), "durable": False}],
            bindings=[
                _binding("topic", "relay", "#.#.#", destination_type="exchange"),
                _binding("relay", "topic", "same", destination_type="exchange"),
                _binding("topic", "work", "#.#.#"),
            ],
        )
    )
    modern = auditor.audit()
    assert modern.topic_binding_compatibility == auditor.topic_binding_compatibility()
    assert modern.structural_cycles.cycles
    historical = auditor.topic_binding_compatibility(target_version="4.2.9")
    assert auditor.audit(topic_binding_target_version="4.2.9") == replace(
        modern, topic_binding_compatibility=historical
    )
    (classic,) = modern.queue_declaration_compatibility
    assert classic.target_version == "4.3" and classic.assumes_default_settings

    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert restored.audit(
        topic_binding_target_version="4.3.9"
    ).topic_binding_compatibility == auditor.topic_binding_compatibility(target_version="4.3.9")
    assert pickle.loads(pickle.dumps(modern)) == modern


def test_missing_routing_key_and_binding_section_stay_indeterminate() -> None:
    topology = ClusterAuditor(
        _response(
            exchanges=[_exchange("topic", "v", "topic")],
            bindings=[_binding("topic", "work")],
        )
    ).topology
    (edge,) = topology.edges
    partial = replace(topology, edges=frozenset({replace(edge, routing_key=None)}))
    report = ClusterAuditor.from_topology(partial).topic_binding_compatibility()
    (finding,) = report.indeterminate_bindings
    assert finding.routing_key is None and finding.hash_wildcard_count is None
    assert finding.status is TopicBindingCompatibilityStatus.ROUTING_KEY_NOT_CAPTURED and finding.limit == 2
    omitted = ClusterAuditor.from_topology(replace(topology, edges=frozenset(), bindings_captured=False))
    assert not omitted.topic_binding_compatibility().bindings_captured
    assert omitted.topic_binding_compatibility().bindings == ()


@pytest.mark.parametrize("target", ["", "   ", None, 443])
def test_topic_binding_invalid_target_uses_sdk_exception(target: object) -> None:
    auditor = ClusterAuditor(_response())
    with pytest.raises(TopologyAnalysisError, match="target_version"):
        auditor.topic_binding_compatibility(target_version=cast("str", target))


@pytest.mark.parametrize("target_kind", [NodeKind.QUEUE, NodeKind.EXCHANGE])
@pytest.mark.parametrize(
    ("source_durable", "target_durable", "classification"),
    [
        (True, True, BindingDurabilityKind.FULLY_DURABLE),
        (True, False, BindingDurabilityKind.SEMI_DURABLE),
        (False, True, BindingDurabilityKind.UNCLASSIFIED),
        (False, False, BindingDurabilityKind.FULLY_TRANSIENT),
    ],
)
def test_binding_durability(
    source_durable: bool, target_durable: bool, classification: BindingDurabilityKind, target_kind: NodeKind
) -> None:
    exchanges = [{**_exchange("entry", "v"), "durable": source_durable}]
    queues = []
    if target_kind == NodeKind.QUEUE:
        queues.append({**_queue("target", "v"), "durable": target_durable})
    else:
        exchanges.append({**_exchange("target", "v"), "durable": target_durable})
    auditor = ClusterAuditor(
        _response(
            global_parameters=[{"name": "internal_cluster_id", "value": "capture"}],
            vhosts=[_vhost("v")],
            queues=queues,
            exchanges=exchanges,
            bindings=[_binding("entry", "target", destination_type=target_kind.value)],
        )
    )

    (finding,) = auditor.binding_durability()

    assert isinstance(finding, BindingDurability)
    assert finding.source == NodeId("v", "entry", NodeKind.EXCHANGE, cluster_id="capture")
    assert finding.target == NodeId("v", "target", target_kind, cluster_id="capture")
    assert finding.source_durable is source_durable
    assert finding.target_durable is target_durable
    assert finding.classification is classification


def test_parallel_and_dangling_bindings_exclude_other_routes() -> None:
    auditor = ClusterAuditor(
        _response(
            vhosts=[_vhost("v"), _vhost("elsewhere")],
            exchanges=[_exchange("entry", "v", **{"alternate-exchange": "fallback"}), _exchange("fallback", "v")],
            queues=[_queue("work", "v", **{"x-dead-letter-exchange": "entry"}), _queue("missing", "elsewhere")],
            bindings=[
                _binding("entry", "work", "another-key"),
                _binding("entry", "work", arguments={"marker": "distinct"}),
                _binding("entry", "work"),
                _binding("entry", "missing"),
                _binding("absent", "work"),
                _binding("absent", "missing-exchange", destination_type="exchange"),
            ],
            parameters=[
                _shovel_param(
                    "copy",
                    "v",
                    **{
                        "src-uri": "amqp:///v",
                        "src-queue": "work",
                        "dest-uri": "amqp:///v",
                        "dest-exchange": "entry",
                    },
                )
            ],
        )
    )

    findings = auditor.binding_durability()

    assert len(findings) == 6
    assert tuple(item.binding for item in findings) == tuple(
        sorted((edge for edge in auditor.topology.edges if edge.kind == EdgeKind.BINDING), key=edge_sort_key)
    )
    assert {edge.kind for edge in auditor.topology.edges} == set(EdgeKind)
    assert all(item.source.name != "" for item in findings)
    assert {
        (item.binding.routing_key, item.binding.arguments)
        for item in findings
        if item.source.name == "entry" and item.target.name == "work"
    } == {("", None), ("", '{"marker": "distinct"}'), ("another-key", None)}
    assert {
        (item.source.name, item.target.name): (item.source_durable, item.target_durable)
        for item in findings
        if item.classification is BindingDurabilityKind.UNKNOWN
    } == {
        ("entry", "missing"): (True, None),
        ("absent", "work"): (None, True),
        ("absent", "missing-exchange"): (None, None),
    }


@pytest.mark.parametrize("version", ["4.2.9", "4.3.8"])
def test_queue_declaration_evidence_and_aggregate(version: str) -> None:
    def observed(name: str, vhost: str = "v", **extra: object) -> QueueResponse:
        fields = {"durable": False, "type": "classic", "arguments": {"x-queue-type": "classic"}, **extra}
        return _observed_queue(name, vhost, **fields)

    omitted = QueueResponse.model_validate(
        observed("omitted").model_dump(by_alias=True, exclude={"exclusive"}, exclude_unset=True)
    )
    auditor = ClusterAuditor(
        _response(
            rabbitmq_version=version,
            vhosts=[_vhost("v"), _vhost("elsewhere"), _vhost("plugin", "plugin-type")],
            queues=[
                *(
                    {**_queue(name, "v"), "durable": False, "auto_delete": True}
                    for name in ("shared", "omitted", "null", "mismatch")
                ),
                {**_queue("shared", "elsewhere"), "durable": False},
                {**_queue("no-observation", "v"), "durable": False, "exclusive": False},
                _queue("durable", "v"),
                {**_queue("quorum", "v", **{"x-queue-type": "quorum"}), "durable": False},
                {**_queue("stream", "v", **{"x-queue-type": "stream"}), "durable": False},
                {**_queue("plugin", "plugin"), "durable": False},
            ],
            exchanges=[_exchange("entry", "v")],
            bindings=[_binding("entry", "shared")],
        ),
        queues=[
            observed("shared", exclusive=False),
            observed("shared", "elsewhere", exclusive=True),
            observed("null", exclusive=None),
            observed("mismatch", durable=True, exclusive=False),
            observed("unexported", exclusive=True),
            omitted,
        ],
        exchanges=[],
    )

    compatibility = auditor.queue_declaration_compatibility()
    indeterminate = QueueDeclarationStatus.INDETERMINATE
    assert [(item.queue.vhost, item.queue.name, item.exclusive, item.status) for item in compatibility] == [
        ("elsewhere", "shared", True, QueueDeclarationStatus.NOT_AFFECTED),
        ("v", "mismatch", None, indeterminate),
        ("v", "no-observation", None, indeterminate),
        ("v", "null", None, indeterminate),
        ("v", "omitted", None, indeterminate),
        ("v", "shared", False, QueueDeclarationStatus.REJECTED_BY_DEFAULT),
    ]
    assert all(isinstance(item, QueueDeclarationCompatibility) for item in compatibility)
    assert all(item.target_version == "4.3" and item.assumes_default_settings for item in compatibility)
    assert compatibility[0].queue.kind is NodeKind.QUEUE

    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert restored.queue_declaration_compatibility() == compatibility
    assert restored.binding_durability() == auditor.binding_durability()
    report = restored.audit()
    assert report.queue_declaration_compatibility == compatibility
    assert report.binding_durability == auditor.binding_durability()
