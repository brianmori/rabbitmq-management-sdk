"""Replay sanitized 4.3 and 4.4 configuration through the public manager boundaries."""

from __future__ import annotations

import json
from pathlib import Path

import httpx2
import pytest

from rabbitmq_management_sdk import ClusterAuditor, DelayedRetryType
from rabbitmq_management_sdk.http_adapter.httpx2 import Httpx2Adapter
from rabbitmq_management_sdk.resources.v4.admin.services import AdminManager
from rabbitmq_management_sdk.resources.v4.policies.services import PolicyManager
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse, QuorumQueueResponse
from rabbitmq_management_sdk.resources.v4.queues.services import QueueManager
from rabbitmq_management_sdk.topology import (
    ConfigurationEvidence,
    ConfigurationSource,
    DeadLetterCoverageStatus,
    NodeId,
    NodeKind,
    PolicyId,
    PolicyKind,
)

pytestmark = pytest.mark.integration
_CAPTURES = Path(__file__).parent / "quorum-configuration"


def test_member_placement_tag_capture_retains_declared_selected_and_effective_settings(tmp_path: Path) -> None:
    replay = json.loads((_CAPTURES / "4.4.2/placement-tags.json").read_text(encoding="utf-8"))
    paths = {section: tmp_path / f"{section}.json" for section in ("definitions", "queues", "exchanges")}
    for section, path in paths.items():
        path.write_text(json.dumps(replay[section]), encoding="utf-8")
    auditor = ClusterAuditor.from_files(
        paths["definitions"], queues_path=paths["queues"], exchanges_path=paths["exchanges"]
    )

    (declaration,) = auditor.definitions.queues
    assert auditor.definitions.rabbitmq_version == "4.4.2"
    assert declaration.arguments.member_placement_tag == "az"
    (regular,) = auditor.definitions.policies
    assert regular.definition.member_placement_tag == "region"
    (parameter,) = auditor.definitions.parameters
    operator = parameter.as_operator_policy()
    assert operator is not None and operator.definition.member_placement_tag == "rack"

    (row,) = replay["queues"]
    queue = QueueResponse.model_validate(row)
    assert isinstance(queue.arguments, QuorumQueueResponse) and queue.arguments.member_placement_tag == "az"
    assert queue.effective_policy_definition is not None
    assert queue.effective_policy_definition.model_dump() == {"member-placement-tag": "rack"}
    assert queue.members == queue.online == [queue.leader] == ["rabbit@captured-node"]
    assert queue.policy == "placement-regular" and queue.operator_policy == "placement-operator"
    for kind, name in ((PolicyKind.REGULAR, regular.name), (PolicyKind.OPERATOR, parameter.name)):
        coverage = auditor.policy_lookup(PolicyId(queue.vhost, name, kind, auditor.topology.cluster_id))
        assert coverage is not None
        assert coverage.selected_resources == (
            NodeId(queue.vhost, queue.name, NodeKind.QUEUE, auditor.topology.cluster_id),
        )


@pytest.mark.parametrize("version", ["4.3.8", "4.4.2"])
def test_quorum_configuration_capture_through_queue_policy_and_definitions_managers(version: str) -> None:
    capture = json.loads((_CAPTURES / version / "configuration.json").read_text(encoding="utf-8"))
    assert capture["broker_version"] == version
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        calls.append(request.url.path)
        responses = {
            "/api/queues/captured/configured": capture["queue"],
            "/api/policies/captured/retry": capture["policy"],
            "/api/definitions": capture["definitions"],
        }
        return httpx2.Response(200, json=responses[request.url.path])

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        queue = QueueManager(adapter, "captured", False).get("configured")
        policy = PolicyManager(adapter, "captured", False).get("retry")
        definitions = AdminManager(adapter, False).export_definitions()

    assert calls == ["/api/queues/captured/configured", "/api/policies/captured/retry", "/api/definitions"]
    assert isinstance(queue.arguments, QuorumQueueResponse)
    assert queue.arguments.delayed_retry_type == DelayedRetryType.ALL
    assert queue.arguments.delayed_retry_min == 1000
    assert queue.arguments.delayed_retry_max == 30_000
    assert queue.arguments.consumer_timeout == 120_000
    assert queue.arguments.consumer_disconnected_timeout == 60_000
    assert queue.arguments.model_dump(by_alias=True, exclude_none=True) == capture["queue"]["arguments"]

    assert policy.definition.delayed_retry_type == DelayedRetryType.ALL
    assert policy.definition.delayed_retry_min == 2000
    assert policy.definition.delayed_retry_max == 40_000
    assert policy.definition.consumer_timeout == 180_000
    assert policy.definition.consumer_disconnected_timeout == 90_000
    assert policy.definition.model_dump() == capture["policy"]["definition"]

    exported = next(queue for queue in definitions.queues if queue.name == "configured")
    assert exported.arguments.delayed_retry_type == DelayedRetryType.ALL
    assert exported.arguments.delayed_retry_min == 1000
    assert exported.arguments.delayed_retry_max == 30_000
    assert exported.arguments.consumer_timeout == 120_000
    assert exported.arguments.consumer_disconnected_timeout == 60_000
    for queue_definition, wire in zip(definitions.queues, capture["definitions"]["queues"], strict=True):
        assert queue_definition.arguments.model_dump() == wire["arguments"]
    assert definitions.policies[0].definition.model_dump() == capture["policy"]["definition"]


@pytest.mark.parametrize("version", ["4.3.8", "4.4.2"])
def test_captured_quorum_configuration_loads_for_audit_without_inventing_routes(version: str, tmp_path: Path) -> None:
    capture = json.loads((_CAPTURES / version / "configuration.json").read_text(encoding="utf-8"))
    path = tmp_path / "definitions.json"
    path.write_text(json.dumps(capture["definitions"]), encoding="utf-8")
    # Retry-only policies need no routing-policy observations. This projection
    # contains no bindings or DLXs, so no consumer return should become a route.
    auditor = ClusterAuditor.from_files(path)
    baseline = json.loads(path.read_text(encoding="utf-8"))
    for queue in baseline["queues"]:
        queue["arguments"] = {"x-queue-type": "quorum"}
    baseline["policies"] = []
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
    reference = ClusterAuditor.from_files(baseline_path)

    assert auditor.topology.all_node_ids == reference.topology.all_node_ids
    assert auditor.topology.edges == reference.topology.edges
    assert auditor.structural_cycles() == reference.structural_cycles()
    assert auditor.message_loop_candidates() == reference.message_loop_candidates()
    assert not auditor.topology.edges
    assert not auditor.structural_cycles().cycles
    assert not auditor.message_loop_candidates().cycles
    assert {queue.id.name for queue in auditor.topology.queues} == {"configured", "policy-queue"}
    assert all(result.status == DeadLetterCoverageStatus.NO_DLX for result in auditor.dead_letter_coverage())
    assert [queue.arguments.model_dump() for queue in auditor.definitions.queues] == [
        queue["arguments"] for queue in capture["definitions"]["queues"]
    ]
    assert auditor.definitions.policies[0].definition.model_dump() == capture["policy"]["definition"]


@pytest.mark.parametrize("filename", ["configuration.json", "operator-configuration.json"])
@pytest.mark.parametrize("version", ["4.3.8", "4.4.2"])
def test_captured_policy_observations_resolve_quorum_delivery_audit(
    version: str, tmp_path: Path, filename: str
) -> None:
    capture = json.loads((_CAPTURES / version / filename).read_text(encoding="utf-8"))
    assert capture["broker_version"] == version
    for section in ("definitions", "queues", "exchanges"):
        (tmp_path / f"{section}.json").write_text(json.dumps(capture[section]), encoding="utf-8")
    auditor = ClusterAuditor.from_files(
        tmp_path / "definitions.json",
        queues_path=tmp_path / "queues.json",
        exchanges_path=tmp_path / "exchanges.json",
    )
    results = {item.queue.name: item.configuration for item in auditor.quorum_delivery_configuration()}
    configured = results["configured"]
    assert configured.broker_version == version
    assert configured.delivery_count_basis.value == "failed"
    assert configured.consumer_timeout.value == 120_000
    assert configured.delayed_retry_min.value == 1000
    assert configured.delayed_retry_type.value == ("returned" if filename.startswith("operator") else "all")
    assert configured.delayed_retry_max.value == (8000 if filename.startswith("operator") else 30_000)
    assert configured.delivery_limit.value == (25 if filename.startswith("operator") else 20)
    if filename.startswith("operator"):
        assert {item.policy_name for item in configured.delayed_retry_min.evidence if item.policy_name} == {
            "retry",
            "operator",
        }
        resource = NodeId("captured", "configured", NodeKind.QUEUE, auditor.topology.cluster_id)
        operator = auditor.policy_lookup(PolicyId("captured", "operator", PolicyKind.OPERATOR, resource.cluster_id))
        regular = auditor.policy_lookup(PolicyId("captured", "retry", PolicyKind.REGULAR, resource.cluster_id))
        assert operator is not None
        assert regular is not None
        assert operator.selected_resources == regular.selected_resources == (resource,)
        assert operator.declaration.apply_to == "quorum_queues"
        assert NodeId("captured", "amq.direct", NodeKind.EXCHANGE, resource.cluster_id) in {
            row.resource for row in auditor.policy_inventory().missing_selections if row.kind is PolicyKind.OPERATOR
        }
    else:
        assert results["policy-queue"].delayed_retry_min.value == 2000
    assert not auditor.structural_cycles().cycles
    assert not auditor.message_loop_candidates().cycles
    assert auditor.audit().quorum_delivery_configuration == auditor.quorum_delivery_configuration()


@pytest.mark.parametrize("version", ["4.3.8", "4.4.2"])
def test_quorum_audit_uses_captured_observations_after_argument_projection(version: str, tmp_path: Path) -> None:
    capture = json.loads((_CAPTURES / version / "operator-configuration.json").read_text(encoding="utf-8"))
    definitions = capture["definitions"]
    # Supply a vhost default so the projected declaration still establishes
    # the queue type. The argument values come from the saved observation.
    definitions["vhosts"] = [{"name": "captured", "metadata": {"default_queue_type": "quorum"}}]
    for queue in definitions["queues"]:
        del queue["arguments"]
    for section in ("definitions", "queues", "exchanges"):
        (tmp_path / f"{section}.json").write_text(json.dumps(capture[section]), encoding="utf-8")
    auditor = ClusterAuditor.from_files(
        tmp_path / "definitions.json",
        queues_path=tmp_path / "queues.json",
        exchanges_path=tmp_path / "exchanges.json",
    )

    (result,) = auditor.quorum_delivery_configuration()
    assert result.configuration.delayed_retry_min.value == 1000
    assert result.configuration.delivery_limit.value == 25
    assert (
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-delivery-limit", -1)
        in result.configuration.delivery_limit.evidence
    )


def test_rabbitmq_42_operator_parameters_are_inventory_declarations(tmp_path: Path) -> None:
    original = Path(__file__).parent / "topology_profiles" / "replay" / "4.2.9" / "full-export-definitions.json"
    capture = json.loads(original.read_text(encoding="utf-8"))
    path = tmp_path / "declarations.json"
    parameters = [
        parameter
        for parameter in capture["parameters"]
        if parameter["component"] == "operator_policy" and parameter["vhost"] == "policy"
    ]
    path.write_text(
        json.dumps({"rabbitmq_version": capture["rabbitmq_version"], "parameters": parameters}), encoding="utf-8"
    )
    auditor = ClusterAuditor.from_files(path)

    assert [row.declaration.id.name for row in auditor.policy_inventory().policies] == [
        "all-queues",
        "classic-queues",
        "quorum.q",
        "quorum.s",
        "stream.queues",
    ]
    row = auditor.policy_lookup(PolicyId("policy", "quorum.s", PolicyKind.OPERATOR))
    assert row is not None
    assert (row.declaration.pattern, row.declaration.apply_to, row.declaration.priority) == (
        "quorum123.*",
        "quorum_queues",
        300,
    )
    assert row.selected_resources == ()
