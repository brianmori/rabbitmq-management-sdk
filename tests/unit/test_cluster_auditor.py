"""Tests for the public ClusterAuditor facade and aggregate report."""

import json
import pickle
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from tests.shared.parser_fixtures import _exchange, _observed_queue, _queue, _response, _shovel_param, _vhost

from rabbitmq_management_sdk import (
    ClusterAuditor,
    RabbitMQError,
    TopologyAnalysisError,
    TopologyAuditReport,
    TopologyDefinitionsError,
    TopologyLoadError,
    TopologyResourceSnapshotError,
    topology,
)
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
from rabbitmq_management_sdk.topology import (
    ClusterTopology,
    CycleSearchResult,
    DirectDependencyInventory,
    EdgeKind,
    StronglyConnectedComponent,
)
from rabbitmq_management_sdk.topology._cycle_algorithms import _johnson

pytestmark = pytest.mark.unit


def _definitions() -> ClusterDefinitionsResponse:
    return ClusterDefinitionsResponse.model_validate(
        {
            "users": [],
            "vhosts": [
                {
                    "name": "audit",
                    "description": "",
                    "tags": [],
                    "metadata": {"description": "", "tags": [], "default_queue_type": "classic"},
                }
            ],
            "permissions": [],
            "topic_permissions": [],
            "global_parameters": [],
            "parameters": [],
            "policies": [],
            "queues": [
                {
                    "name": "cycle-queue",
                    "vhost": "audit",
                    "durable": True,
                    "auto_delete": False,
                    "arguments": {"x-queue-type": "classic", "x-dead-letter-exchange": "cycle-exchange"},
                },
                {
                    "name": "unreachable-queue",
                    "vhost": "audit",
                    "durable": True,
                    "auto_delete": False,
                    "arguments": {"x-queue-type": "classic"},
                },
            ],
            "exchanges": [
                {
                    "name": "cycle-exchange",
                    "vhost": "audit",
                    "type": "direct",
                    "durable": True,
                    "auto_delete": False,
                    "internal": False,
                    "arguments": {},
                },
                {
                    "name": "discard",
                    "vhost": "audit",
                    "type": "fanout",
                    "durable": True,
                    "auto_delete": False,
                    "internal": False,
                    "arguments": {},
                },
                {
                    "name": "internal-unreachable",
                    "vhost": "audit",
                    "type": "direct",
                    "durable": True,
                    "auto_delete": False,
                    "internal": True,
                    "arguments": {},
                },
            ],
            "bindings": [
                {
                    "source": "cycle-exchange",
                    "vhost": "audit",
                    "destination": "cycle-queue",
                    "destination_type": "queue",
                    "routing_key": "",
                    "arguments": {},
                }
            ],
        }
    )


def _definitions_with_an_extra_structural_cycle() -> ClusterDefinitionsResponse:
    data = _definitions().model_dump(by_alias=True)
    data["bindings"].append(
        {
            "source": "cycle-exchange",
            "vhost": "audit",
            "destination": "cycle-exchange",
            "destination_type": "exchange",
            "routing_key": "self",
            "arguments": {},
        }
    )
    return ClusterDefinitionsResponse.model_validate(data)


def test_audit_returns_all_findings_from_the_public_facade() -> None:
    auditor = ClusterAuditor(_definitions())

    report = auditor.audit()

    assert isinstance(report, TopologyAuditReport)
    assert isinstance(report.structural_cycles, CycleSearchResult)
    assert report.structural_cycles == auditor.structural_cycles()
    assert report.structural_cycles.truncated is False
    assert report.message_loop_candidates.cycles == report.structural_cycles.cycles
    assert report.message_loop_candidates.truncated is False
    assert [exchange.id.name for exchange in report.black_hole_exchanges] == ["discard", "internal-unreachable"]
    assert [exchange.id.name for exchange in report.unreachable_internal_exchanges] == ["internal-unreachable"]
    assert [queue.id.name for queue in report.queues_without_declared_ingress] == ["unreachable-queue"]
    assert report.cross_vhost_shovels == ()
    assert report.shovels_with_unconfirmed_endpoints == ()
    assert report.shovels_with_unresolved_vhost == ()
    assert report.dangling_edges == ()
    assert report.competing_shovel_consumers == ()
    assert report.fanout_exchange_bindings == auditor.fanout_exchange_bindings()
    assert report.fanout_exchange_bindings[0].exchange.id.name == "discard"
    assert report.fanout_exchange_bindings[0].queues == ()
    assert report.queue_type_inventory == auditor.queue_type_inventory()
    assert report.queue_type_inventory.queue_count == 2
    assert report.dead_letter_coverage == auditor.dead_letter_coverage()
    assert report.queue_limits == auditor.queue_limits()
    assert report.stream_retention == auditor.stream_retention() == ()
    assert report.exchange_routing_coverage == auditor.exchange_routing_coverage()
    assert report.quorum_delivery_configuration == auditor.quorum_delivery_configuration() == ()
    assert report.direct_dependency_inventory == auditor.direct_dependency_inventory()
    assert report.binding_durability == auditor.binding_durability()
    assert report.queue_declaration_compatibility == auditor.queue_declaration_compatibility()
    assert report.vhost_permissions_inventory == auditor.vhost_permissions_inventory()
    assert report.permission_exposure == auditor.permission_exposure()
    assert report.policy_inventory == auditor.policy_inventory()
    assert report.catch_all_policy_scopes == auditor.catch_all_policy_scopes()
    assert report.potential_policy_priority_ties == auditor.potential_policy_priority_ties()
    assert report.policy_shadowing == auditor.policy_shadowing()
    assert report.policy_exchange_references == auditor.policy_exchange_references()


def test_topology_finding_types_are_exported_and_old_report_arguments_still_work() -> None:
    report = TopologyAuditReport(
        CycleSearchResult((), False),
        CycleSearchResult((), False),
        (),
        (),
        (),
        (),
        (),
        (),
        (),
    )

    assert report.direct_dependency_inventory == DirectDependencyInventory()
    assert report.queue_limits == ()
    assert report.stream_retention == ()
    assert report.binding_durability == ()
    assert report.queue_declaration_compatibility == ()
    assert report.vhost_permissions_inventory == topology.VhostPermissionsInventory()
    assert report.permission_exposure == topology.PermissionExposureReport()
    assert report.policy_inventory == topology.PolicyInventory()
    assert report.catch_all_policy_scopes == ()
    assert report.potential_policy_priority_ties == ()
    assert report.policy_shadowing == ()
    assert report.policy_exchange_references == ()
    assert report.policy_contracts == ()
    assert {
        "CapturedPermissionId",
        "PermissionExposureReport",
        "PermissionGrantConflict",
        "PermissionWildcardField",
        "PrincipalPermissionExposure",
        "DirectDependencyInventory",
        "DirectReference",
        "DirectReferenceRole",
        "ResourceDependencies",
        "BindingDurability",
        "BindingDurabilityKind",
        "QueueDeclarationCompatibility",
        "QueueDeclarationStatus",
        "StreamConfigurationEvidenceChange",
        "StreamConfigurationEvidenceComparison",
        "StreamInitialOffset",
        "StreamRetention",
        "StreamRetentionStatus",
        "StreamSegmentSize",
        "VhostPermissionsInventory",
        "VhostPermissions",
        "VhostPermission",
        "VhostTopicPermission",
        "VhostLimit",
        "VhostLimitStatus",
        "PolicyCoverage",
        "PolicyCondition",
        "PolicyConditionKind",
        "PolicyConditionResult",
        "PolicyContract",
        "PolicyContractResult",
        "PolicyDeclaration",
        "PolicyExchangeReference",
        "PolicyExchangeReferenceKind",
        "PolicyExchangeReferenceStatus",
        "PolicyId",
        "PolicyInventory",
        "PolicyKind",
        "PolicySelection",
        "PolicySelectionStatus",
        "PolicyShadowing",
        "CatchAllPolicyScope",
        "PotentialPolicyPriorityTie",
    } <= set(topology.__all__)


def test_aggregate_with_cached_dependency_lookup_can_be_pickled() -> None:
    auditor = ClusterAuditor(_definitions())
    report = auditor.audit()
    by_resource = report.direct_dependency_inventory.by_resource
    restored = pickle.loads(pickle.dumps(report))

    assert restored == report
    assert restored.direct_dependency_inventory.by_resource == by_resource


def test_exchange_routing_coverage_survives_graph_transfer_and_source_mutation() -> None:
    definitions = _definitions()
    auditor = ClusterAuditor(definitions)
    expected = auditor.exchange_routing_coverage(routing_key="")
    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    definitions.exchanges.clear()
    definitions.bindings.clear()
    assert restored.exchange_routing_coverage(routing_key="") == expected
    assert auditor.exchange_routing_coverage(routing_key="") == expected
    assert restored.audit().exchange_routing_coverage == auditor.audit().exchange_routing_coverage


def test_dead_letter_coverage_survives_graph_transfer_without_source_definitions() -> None:
    source = ClusterAuditor(_definitions())
    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(source.topology)))

    assert restored.dead_letter_coverage() == source.dead_letter_coverage()
    assert restored.audit().dead_letter_coverage == source.audit().dead_letter_coverage


def test_queue_inventory_survives_graph_transfer_and_source_mutation() -> None:
    definitions = _response(vhosts=[_vhost("empty", "stream"), _vhost("v", "quorum")], queues=[_queue("q", "v")])
    auditor = ClusterAuditor(definitions)
    expected = auditor.queue_type_inventory()

    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    definitions.vhosts.clear()
    definitions.queues.clear()

    assert [(vhost.vhost, vhost.default_queue_type) for vhost in expected.vhosts] == [
        ("empty", "stream"),
        ("v", "quorum"),
    ]
    assert restored.queue_type_inventory() == expected
    assert restored.audit().queue_type_inventory == expected
    assert auditor.queue_type_inventory() == expected


def test_fanout_replication_is_included_in_public_audit_and_graph_transfer() -> None:
    definitions = _response(
        vhosts=[_vhost("v")],
        queues=[_queue("q", "v", **{"x-queue-type": "quorum"})],
        exchanges=[_exchange("events", "v", "fanout")],
        bindings=[
            {
                "vhost": "v",
                "source": "events",
                "destination": "q",
                "destination_type": "queue",
                "routing_key": "",
                "arguments": {},
            }
        ],
    )
    observation = _observed_queue("q", "v", members=["a", "b", "c"])
    auditor = ClusterAuditor(definitions, queues=[observation], exchanges=[])

    (group,) = auditor.fanout_exchange_bindings()

    assert group.queues[0].replication_factor == 3
    assert group.queues[0].id.vhost == "v"
    assert group.queues[0].durable is True
    assert (group.queue_count, group.durable_queue_count, group.quorum_queue_count, group.quorum_member_count) == (
        1,
        1,
        1,
        3,
    )
    assert auditor.audit().fanout_exchange_bindings == (group,)
    topology = pickle.loads(pickle.dumps(auditor.topology))
    assert ClusterAuditor.from_topology(topology).fanout_exchange_bindings() == (group,)
    assert observation.members is not None
    observation.members.clear()
    assert auditor.fanout_exchange_bindings() == (group,)
    assert ClusterAuditor(definitions).fanout_exchange_bindings()[0].queues[0].replication_factor is None
    definitions_only = ClusterAuditor(definitions).fanout_exchange_bindings()[0]
    assert definitions_only.known_quorum_member_count == 0
    assert definitions_only.quorum_queues_without_membership_count == 1
    assert definitions_only.quorum_member_count is None


@pytest.mark.parametrize(
    "second_source",
    [
        {"src-protocol": "local", "src-uri": "amqp:///source", "src-queue": "shared"},
        {"src-uri": "amqp:///source", "src-queue": "shared"},
        {"src-uri": ["amqp://broker-a/source", "amqp://broker-b/source"], "src-queue": "shared"},
        {
            "src-protocol": "amqp10",
            "src-uri": "amqp://broker-b?hostname=vhost:source",
            "src-address": "/queues/shared",
        },
    ],
)
def test_competing_shovel_consumers_are_included_in_the_public_audit(second_source: dict[str, object]) -> None:
    definitions = _response(
        vhosts=[_vhost("source")],
        queues=[_queue("shared", "source")],
        parameters=[
            _shovel_param(
                name,
                "source",
                **source,
                **{"dest-uri": "amqp://remote/destination", "dest-queue": "out"},
            )
            for name, source in (
                ("first", {"src-uri": "amqp://broker-a/source", "src-queue": "shared"}),
                ("second", second_source),
            )
        ],
    )
    auditor = ClusterAuditor(definitions, in_cluster_amqp_hosts={"broker-a", "broker-b"})

    (group,) = auditor.competing_shovel_consumers()

    assert group.queue.vhost == "source"
    assert group.queue.name == "shared"
    assert [shovel.id.name for shovel in group.shovels] == ["first", "second"]
    assert auditor.audit().competing_shovel_consumers == (group,)
    assert ClusterAuditor.from_topology(auditor.topology).competing_shovel_consumers() == (group,)


def test_unconfirmed_failover_host_prevents_a_competing_consumer_finding() -> None:
    definitions = _response(
        parameters=[
            _shovel_param(
                name,
                "source",
                **{
                    "src-uri": uri,
                    "src-queue": "shared",
                    "dest-uri": "amqp:///destination",
                    "dest-queue": "out",
                },
            )
            for name, uri in (
                ("local", "amqp:///source"),
                ("mixed-failover", ["amqp://broker-a/source", "amqp://unconfirmed/source"]),
            )
        ]
    )

    auditor = ClusterAuditor(definitions, in_cluster_amqp_hosts={"broker-a"})

    assert auditor.competing_shovel_consumers() == ()


def test_competing_shovels_to_an_undeclared_queue_also_retain_dangling_edges() -> None:
    definitions = _response(
        parameters=[
            _shovel_param(
                name,
                "source",
                **{
                    "src-protocol": "local",
                    "src-uri": "amqp:///source",
                    "src-queue": "shared",
                    "dest-uri": "amqp://remote/destination",
                },
            )
            for name in ("one", "two")
        ]
    )

    report = ClusterAuditor(definitions).audit()

    (group,) = report.competing_shovel_consumers
    assert len(report.dangling_edges) == 2
    assert all(edge.source == group.queue for edge in report.dangling_edges)


def test_audit_reuses_a_complete_structural_cycle_enumeration() -> None:
    auditor = ClusterAuditor(_definitions_with_an_extra_structural_cycle())

    with patch("rabbitmq_management_sdk.topology.cycles._johnson", wraps=_johnson) as johnson:
        report = auditor.audit()

    assert johnson.call_count == 1
    assert len(report.structural_cycles.cycles) == 2
    assert len(report.message_loop_candidates.cycles) == 1
    assert any(
        report.message_loop_candidates.cycles[0] is structural_cycle
        for structural_cycle in report.structural_cycles.cycles
    )


def test_audit_searches_candidates_separately_when_structural_cycles_are_truncated() -> None:
    auditor = ClusterAuditor(_definitions_with_an_extra_structural_cycle())

    with patch("rabbitmq_management_sdk.topology.cycles._johnson", wraps=_johnson) as johnson:
        report = auditor.audit(max_cycles=1)

    assert johnson.call_count == 2
    assert len(report.structural_cycles.cycles) == 1
    assert report.structural_cycles.truncated is True
    assert len(report.message_loop_candidates.cycles) == 1
    assert report.message_loop_candidates.truncated is False
    assert {edge.kind for edge in report.message_loop_candidates.cycles[0].edges} == {
        EdgeKind.BINDING,
        EdgeKind.DEAD_LETTER,
    }


def test_cluster_identity_metadata_is_available_from_the_facade() -> None:
    definitions = _definitions().model_copy(update={"original_cluster_name": "name-recorded-by-the-export"})
    auditor = ClusterAuditor(definitions, cluster_label="production-eu-west-1")

    assert isinstance(auditor.topology, ClusterTopology)
    assert auditor.cluster_id is None
    assert auditor.cluster_name == "name-recorded-by-the-export"
    assert auditor.cluster_label == "production-eu-west-1"
    assert auditor.topology.cluster_name == auditor.cluster_name
    assert auditor.topology.cluster_label == auditor.cluster_label


def test_from_topology_reuses_the_complete_graph_without_retaining_definitions() -> None:
    definitions_auditor = ClusterAuditor(_definitions())

    topology_auditor = ClusterAuditor.from_topology(definitions_auditor.topology)

    assert topology_auditor.topology is definitions_auditor.topology
    assert topology_auditor.audit() == definitions_auditor.audit()
    with pytest.raises(TopologyAnalysisError, match="Definitions are unavailable"):
        _ = topology_auditor.definitions


def test_from_topology_rejects_an_invalid_domain_value() -> None:
    with pytest.raises(TopologyAnalysisError, match="topology must be ClusterTopology") as error:
        ClusterAuditor.from_topology("not-a-topology")  # type: ignore[arg-type]

    assert isinstance(error.value, RabbitMQError)


def test_facade_exposes_complete_and_cyclic_scc_views() -> None:
    auditor = ClusterAuditor(_definitions())

    components = auditor.strongly_connected_components()
    cyclic_components = auditor.cyclic_components()

    assert all(isinstance(component, StronglyConnectedComponent) for component in components)
    assert frozenset(node for component in components for node in component.nodes) == auditor.topology.all_node_ids
    assert cyclic_components == tuple(component for component in components if component.is_cyclic)
    assert len(cyclic_components) == 1
    assert {node.name for node in cyclic_components[0].nodes} == {"cycle-exchange", "cycle-queue"}


def test_exchange_observations_supply_referenced_system_exchanges() -> None:
    definitions = ClusterDefinitionsResponse.model_validate(
        {
            "vhosts": [{"name": "audit", "metadata": {"default_queue_type": "classic"}}],
            "queues": [
                {
                    "name": "events",
                    "vhost": "audit",
                    "durable": True,
                    "auto_delete": False,
                    "arguments": {"x-queue-type": "classic"},
                }
            ],
            "bindings": [
                {
                    "source": "amq.rabbitmq.trace",
                    "vhost": "audit",
                    "destination": "events",
                    "destination_type": "queue",
                    "routing_key": "#",
                    "arguments": {},
                }
            ],
        }
    )
    observed_exchange = ExchangeResponse.model_validate(
        {
            "name": "amq.rabbitmq.trace",
            "vhost": "audit",
            "type": "topic",
            "durable": True,
            "auto_delete": False,
            "internal": True,
            "arguments": {},
        }
    )

    auditor = ClusterAuditor(definitions, queues=[], exchanges=[observed_exchange])

    assert auditor.dangling_edges() == ()


def test_from_files_wraps_invalid_definitions_json_in_a_topology_load_error(tmp_path: Path) -> None:
    dump_path = tmp_path / "invalid.json"
    dump_path.write_text("{ definitely not JSON", encoding="utf-8")

    with pytest.raises(TopologyLoadError) as error:
        ClusterAuditor.from_files(dump_path)

    assert isinstance(error.value, RabbitMQError)
    assert error.value.__cause__ is not None


@pytest.mark.parametrize("resource", ["definitions", "queues", "exchanges"])
def test_from_files_wraps_oversized_json_integers(tmp_path: Path, resource: str) -> None:
    paths = {name: tmp_path / f"{name}.json" for name in ("definitions", "queues", "exchanges")}
    paths["definitions"].write_text('{"vhosts": []}', encoding="utf-8")
    paths["queues"].write_text("[]", encoding="utf-8")
    paths["exchanges"].write_text("[]", encoding="utf-8")
    limit = sys.int_info.str_digits_check_threshold
    paths[resource].write_text('{"unused":' + "7" * (limit + 1) + "}", encoding="utf-8")

    previous_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(limit)
        with pytest.raises(TopologyLoadError, match="Could not load") as error:
            ClusterAuditor.from_files(
                paths["definitions"], queues_path=paths["queues"], exchanges_path=paths["exchanges"]
            )
    finally:
        sys.set_int_max_str_digits(previous_limit)

    assert isinstance(error.value, RabbitMQError)
    assert isinstance(error.value.__cause__, ValueError)


@pytest.mark.parametrize("decoder_error", [ValueError("decoder rejected value"), RecursionError("nested JSON")])
def test_from_files_preserves_decoder_failure_cause(tmp_path: Path, decoder_error: Exception) -> None:
    dump_path = tmp_path / "definitions.json"
    dump_path.write_text("{}", encoding="utf-8")

    with (
        patch("rabbitmq_management_sdk.client.cluster_auditor.json.load", side_effect=decoder_error),
        pytest.raises(TopologyLoadError) as error,
    ):
        ClusterAuditor.from_files(dump_path)

    assert isinstance(error.value, RabbitMQError)
    assert error.value.__cause__ is decoder_error


def test_from_files_wraps_definitions_schema_errors_in_a_topology_definitions_error(tmp_path: Path) -> None:
    dump_path = tmp_path / "invalid-schema.json"
    dump_path.write_text('{"queues": [{}]}', encoding="utf-8")

    with pytest.raises(TopologyDefinitionsError) as error:
        ClusterAuditor.from_files(dump_path)

    assert isinstance(error.value, RabbitMQError)
    assert error.value.__cause__ is not None


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({}, id="empty-object"),
        pytest.param({"unrelated": True}, id="unrecognized-object"),
        pytest.param({"error": "not_authorised", "reason": "fixture"}, id="error-response"),
        pytest.param({"error": "not_authorised", "queues": []}, id="error-with-definitions-section"),
        pytest.param(
            {
                "rabbitmq_definition_format": "single_virtual_host",
                "original_vhost_name": "/",
                "queues": [],
                "exchanges": [],
                "bindings": [],
            },
            id="empty-single-vhost-export",
        ),
        pytest.param({"rabbitmq_definition_format": "single_virtual_host", "queues": []}, id="single-vhost-format"),
        pytest.param({"original_vhost_name": "/", "queues": []}, id="single-vhost-without-format"),
        pytest.param({"rabbitmq_definition_format": "future_format", "queues": []}, id="incompatible-format"),
        pytest.param([], id="array"),
        pytest.param(None, id="null"),
    ],
)
def test_from_files_rejects_invalid_definitions_envelopes(tmp_path: Path, payload: object) -> None:
    dump_path = tmp_path / "invalid-envelope.json"
    dump_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(TopologyDefinitionsError, match="invalid schema") as error:
        ClusterAuditor.from_files(dump_path)

    assert isinstance(error.value, RabbitMQError)
    assert isinstance(error.value.__cause__, ValidationError)


def test_from_files_accepts_a_valid_empty_cluster_export(tmp_path: Path) -> None:
    dump_path = tmp_path / "empty-cluster.json"
    dump_path.write_text(
        json.dumps(
            {
                "rabbitmq_definition_format": "cluster",
                "vhosts": [],
                "queues": [],
                "exchanges": [],
                "bindings": [],
            }
        ),
        encoding="utf-8",
    )

    auditor = ClusterAuditor.from_files(dump_path)

    empty_topology = ClusterTopology(exchanges=frozenset(), queues=frozenset(), shovels=frozenset(), edges=frozenset())
    assert auditor.topology == empty_topology
    assert auditor.audit() == ClusterAuditor.from_topology(empty_topology).audit()


def test_from_files_preserves_legacy_definitions_without_version_or_format_metadata(tmp_path: Path) -> None:
    data = _definitions().model_dump(by_alias=True, exclude_unset=True)
    dump_path = tmp_path / "legacy-definitions.json"
    dump_path.write_text(json.dumps(data), encoding="utf-8")

    auditor = ClusterAuditor.from_files(dump_path)

    assert "rabbitmq_definition_format" not in data
    assert "rabbitmq_version" not in data
    assert auditor.topology == ClusterAuditor(_definitions()).topology
    assert len(auditor.audit().message_loop_candidates.cycles) == 1


def test_in_memory_resource_observations_must_be_an_all_or_nothing_pair() -> None:
    with pytest.raises(TopologyAnalysisError, match="queues and exchanges"):
        ClusterAuditor(_definitions(), queues=[])


def test_from_files_resource_paths_must_be_an_all_or_nothing_pair(tmp_path: Path) -> None:
    queues_path = tmp_path / "queues.json"
    queues_path.write_text("[]", encoding="utf-8")

    with pytest.raises(TopologyAnalysisError, match="queues_path and exchanges_path"):
        ClusterAuditor.from_files(tmp_path / "definitions.json", queues_path=queues_path)


def test_from_files_wraps_invalid_resource_snapshot_schema(tmp_path: Path) -> None:
    definitions_path = tmp_path / "definitions.json"
    queues_path = tmp_path / "queues.json"
    exchanges_path = tmp_path / "exchanges.json"
    definitions_path.write_text(_definitions().model_dump_json(by_alias=True), encoding="utf-8")
    queues_path.write_text('{"items": []}', encoding="utf-8")
    exchanges_path.write_text("[]", encoding="utf-8")

    with pytest.raises(TopologyResourceSnapshotError, match="must be a JSON array") as error:
        ClusterAuditor.from_files(
            definitions_path,
            queues_path=queues_path,
            exchanges_path=exchanges_path,
        )

    assert isinstance(error.value, RabbitMQError)
