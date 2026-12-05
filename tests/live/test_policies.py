from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from tests.shared.live_broker import wait_for

from rabbitmq_management_sdk import AuditCapture, ClassicQueueRequest, NotFoundError, QueueRequest, QuorumQueueRequest
from rabbitmq_management_sdk.resources.v4.policies.schemas import (
    OperatorPolicyApplyTo,
    OperatorPolicyRequest,
    PolicyApplyTo,
    PolicyDefinition,
    PolicyRequest,
)
from rabbitmq_management_sdk.topology import PolicyKind

if TYPE_CHECKING:
    from pathlib import Path

    from tests.shared.live_broker import ManagementAPI

    from rabbitmq_management_sdk.client.rabbitmq_client import RabbitMQClient


@pytest.mark.live
def test_create_get_delete_regular_policy(live_client: RabbitMQClient) -> None:
    name = "sdk-live-regular-policy"
    request = PolicyRequest(
        pattern="^sdk-live-regular-",
        definition=PolicyDefinition(max_length=1000),
        priority=1,
        apply_to=PolicyApplyTo.QUEUES,
    )

    live_client.policies.create(name, request)
    try:
        response = live_client.policies.get(name)
        assert response.name == name
        assert response.pattern == request.pattern
        assert response.priority == request.priority
        assert response.apply_to == request.apply_to
        assert response.definition.max_length == 1000
    finally:
        live_client.policies.delete(name)
    with pytest.raises(NotFoundError):
        live_client.policies.get(name)


@pytest.mark.live
def test_policy_shadowing_and_broker_selections_survive_capture_replay(
    live_client: RabbitMQClient, live_vhost: str, tmp_path: Path
) -> None:
    pattern = r"^orders\."
    definition = PolicyDefinition(max_length_bytes=100000)
    for name, priority, scope in (("baseline", 10, "queues"), ("quorum-first", 20, "quorum_queues")):
        live_client.policies.create(
            name,
            PolicyRequest(pattern=pattern, priority=priority, definition=definition, apply_to=PolicyApplyTo(scope)),
        )
        live_client.operator_policies.create(
            name,
            OperatorPolicyRequest(
                pattern=pattern, priority=priority, definition=definition, apply_to=OperatorPolicyApplyTo(scope)
            ),
        )

    live_client.queues.create("orders.classic", QueueRequest(arguments=ClassicQueueRequest()))
    live_client.queues.create("orders.quorum", QueueRequest(arguments=QuorumQueueRequest()))

    def selected_policies_match() -> bool:
        classic = live_client.queues.get("orders.classic")
        quorum = live_client.queues.get("orders.quorum")
        return (classic.policy, classic.operator_policy, quorum.policy, quorum.operator_policy) == (
            "baseline",
            "baseline",
            "quorum-first",
            "quorum-first",
        )

    wait_for(selected_policies_match, "regular and operator policy selections")
    capture = live_client.collect_audit_capture()
    path = tmp_path / "policy-shadowing.json"
    capture.save(path)
    auditor = AuditCapture.load(path).to_auditor()

    findings = tuple(row for row in auditor.policy_shadowing() if row.declaration.id.vhost == live_vhost)
    assert [row.declaration.id.kind for row in findings] == [PolicyKind.OPERATOR, PolicyKind.REGULAR]
    assert auditor.policy_shadowing() == capture.to_auditor().policy_shadowing() == auditor.audit().policy_shadowing
    for row in findings:
        assert row.declaration.id.name == "baseline"
        assert row.covered_resource_types == ("quorum",)
        assert row.remaining_resource_types == ("classic", "stream")
        (higher,) = row.higher_priority_policies
        assert higher.id.name == "quorum-first"
        assert higher.id.kind == row.declaration.id.kind

        baseline = auditor.policy_lookup(row.declaration.id)
        winning = auditor.policy_lookup(higher.id)
        assert baseline is not None and winning is not None
        assert [item.name for item in baseline.selected_resources] == ["orders.classic"]
        assert [item.name for item in winning.selected_resources] == ["orders.quorum"]


@pytest.mark.live
def test_legacy_leader_locators_round_trip_from_broker(
    live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    vhost_path = quote(live_vhost, safe="")
    policy_locators = ("random", "least-leaders")
    queue_locators = (*policy_locators, "min-masters")
    for locator in policy_locators:
        management_api.request(
            "PUT",
            f"policies/{vhost_path}/{locator}",
            {
                "pattern": f"^{locator}$",
                "definition": {"queue-leader-locator": locator},
                "priority": 0,
                "apply-to": "quorum_queues",
            },
        )
        assert live_client.policies.get(locator).definition.queue_leader_locator == locator

    for locator in queue_locators:
        management_api.request(
            "PUT",
            f"queues/{vhost_path}/{locator}",
            {
                "durable": True,
                "auto_delete": False,
                "arguments": {"x-queue-type": "quorum", "x-queue-leader-locator": locator},
            },
        )

    definitions = live_client.admin.export_definitions()
    assert {
        policy.name: policy.definition.queue_leader_locator
        for policy in definitions.policies
        if policy.vhost == live_vhost
    } == {locator: locator for locator in policy_locators}
    assert {
        queue.name: queue.arguments.queue_leader_locator for queue in definitions.queues if queue.vhost == live_vhost
    } == {locator: locator for locator in queue_locators}


@pytest.mark.live
def test_create_get_delete_operator_policy(live_client: RabbitMQClient) -> None:
    name = "sdk-live-operator-policy"
    request = OperatorPolicyRequest(
        pattern="^sdk-live-operator-",
        definition=PolicyDefinition(max_length=1000),
        priority=1,
        apply_to=OperatorPolicyApplyTo.QUEUES,
    )

    live_client.operator_policies.create(name, request)
    try:
        response = live_client.operator_policies.get(name)
        assert response.name == name
        assert response.pattern == request.pattern
        assert response.priority == request.priority
        assert response.apply_to == request.apply_to
        assert response.definition.max_length == 1000
    finally:
        live_client.operator_policies.delete(name)
    with pytest.raises(NotFoundError):
        live_client.operator_policies.get(name)
