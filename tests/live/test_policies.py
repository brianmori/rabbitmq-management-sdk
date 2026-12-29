from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from tests.shared.live_broker import wait_for

from rabbitmq_management_sdk import (
    AuditCapture,
    ClassicQueueRequest,
    ClusterAuditor,
    NotFoundError,
    QueueRequest,
    QuorumQueueRequest,
    StreamQueueRequest,
)
from rabbitmq_management_sdk.resources.v4.policies.schemas import (
    OperatorPolicyApplyTo,
    OperatorPolicyRequest,
    PolicyApplyTo,
    PolicyDefinition,
    PolicyRequest,
)
from rabbitmq_management_sdk.topology import PolicyExchangeReferenceStatus, PolicyKind, PolicySettingDifference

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
def test_dormant_policy_exchange_references_use_broker_listing(
    live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI, tmp_path: Path
) -> None:
    vhost_path = quote(live_vhost, safe="")
    management_api.request(
        "PUT", f"exchanges/{vhost_path}/internal-parking", {"type": "fanout", "durable": True, "internal": True}
    )
    for name, scope, definition in (
        ("alternate", PolicyApplyTo.EXCHANGES, PolicyDefinition(alternate_exchange="internal-parking")),
        ("dlx", PolicyApplyTo.QUEUES, PolicyDefinition(dead_letter_exchange="absent-parking")),
    ):
        live_client.policies.create(
            name, PolicyRequest(pattern="^future$", priority=1, definition=definition, apply_to=scope)
        )

    export_only = ClusterAuditor(live_client.admin.export_definitions())
    assert [
        (row.policy.name, row.status)
        for row in export_only.policy_exchange_references()
        if row.policy.vhost == live_vhost
    ] == [
        ("alternate", PolicyExchangeReferenceStatus.UNDETERMINED),
        ("dlx", PolicyExchangeReferenceStatus.UNDETERMINED),
    ]

    path = tmp_path / "policy-references.json"
    live_client.collect_audit_capture().save(path)
    auditor = AuditCapture.load(path).to_auditor()
    references = tuple(row for row in auditor.policy_exchange_references() if row.policy.vhost == live_vhost)
    assert [(row.policy.name, row.target.name, row.status) for row in references] == [
        ("alternate", "internal-parking", PolicyExchangeReferenceStatus.PRESENT),
        ("dlx", "absent-parking", PolicyExchangeReferenceStatus.MISSING),
    ]
    assert auditor.audit().policy_exchange_references == auditor.policy_exchange_references()
    assert all(node.id.vhost != live_vhost for node in auditor.topology.nodes)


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
@pytest.mark.parametrize(
    ("high_definition", "selected_policy"),
    [
        pytest.param(PolicyDefinition(message_ttl=1000), "low", id="ineligible-higher-policy"),
        pytest.param(PolicyDefinition(max_length_bytes=2048), "high", id="eligible-higher-policy"),
    ],
)
def test_policy_shadowing_requires_stream_eligibility(
    live_client: RabbitMQClient, live_vhost: str, high_definition: PolicyDefinition, selected_policy: str
) -> None:
    for name, priority, scope, definition in (
        ("low", 1, PolicyApplyTo.STREAMS, PolicyDefinition(max_length_bytes=1024)),
        ("high", 2, PolicyApplyTo.QUEUES, high_definition),
    ):
        live_client.policies.create(
            name, PolicyRequest(pattern="^review", priority=priority, apply_to=scope, definition=definition)
        )

    queue_name = "review-stream"
    live_client.queues.create(queue_name, QueueRequest(arguments=StreamQueueRequest()))
    wait_for(lambda: live_client.queues.get(queue_name).policy == selected_policy, "stream selects eligible policy")

    auditor = live_client.collect_audit_capture().to_auditor()
    assert [
        row.policy_name
        for row in auditor.policy_inventory().selections
        if row.resource.vhost == live_vhost and row.resource.name == queue_name and row.kind == PolicyKind.REGULAR
    ] == [selected_policy]
    findings = auditor.policy_shadowing()
    assert auditor.audit().policy_shadowing == findings
    vhost_findings = tuple(row for row in findings if row.declaration.id.vhost == live_vhost)
    if selected_policy == "low":
        assert vhost_findings == ()
    else:
        (finding,) = vhost_findings
        assert finding.declaration.id.name == "low"
        assert [policy.id.name for policy in finding.higher_priority_policies] == ["high"]
        assert finding.covered_resource_types == ("stream",)
        assert finding.fully_shadowed


@pytest.mark.live
def test_fractional_tie_consequences_compare_broker_declarations_and_replay_selections(
    live_client: RabbitMQClient, live_vhost: str, tmp_path: Path
) -> None:
    queue_name = "orders.tied"
    pattern = r"^orders\.tied$"
    for name, ttl, exchange, byte_limit in (("a", 1000, "parking-a", 4000), ("b", 2000, "parking-b", 8000)):
        live_client.policies.create(
            name,
            PolicyRequest(
                pattern=pattern,
                priority=1.5,
                apply_to=PolicyApplyTo.QUEUES,
                definition=PolicyDefinition(message_ttl=ttl, dead_letter_exchange=exchange),
            ),
        )
        live_client.operator_policies.create(
            name,
            OperatorPolicyRequest(
                pattern=pattern,
                priority=1.5,
                apply_to=OperatorPolicyApplyTo.QUEUES,
                definition=PolicyDefinition(max_length_bytes=byte_limit),
            ),
        )
        assert live_client.policies.get(name).priority == live_client.operator_policies.get(name).priority == 1.5

    export_only = ClusterAuditor(live_client.admin.export_definitions())
    before = {
        row.tie.first.id.kind: row
        for row in export_only.policy_priority_tie_consequences()
        if row.tie.first.id.vhost == live_vhost
    }
    assert all(not row.first_selected_resources and not row.second_selected_resources for row in before.values())
    assert {kind: row.differences for kind, row in before.items()} == {
        PolicyKind.REGULAR: (
            PolicySettingDifference("dead-letter-exchange", "parking-a", "parking-b", ("classic", "quorum")),
            PolicySettingDifference("message-ttl", 1000, 2000, ("classic", "quorum")),
        ),
        PolicyKind.OPERATOR: (
            PolicySettingDifference("max-length-bytes", 4000, 8000, ("classic", "quorum", "stream")),
        ),
    }

    live_client.queues.create(queue_name, QueueRequest(arguments=QuorumQueueRequest()))

    def tied_policies_selected() -> bool:
        queue = live_client.queues.get(queue_name)
        return queue.policy in {"a", "b"} and queue.operator_policy in {"a", "b"}

    wait_for(tied_policies_selected, "regular and operator selections from tied policies")
    path = tmp_path / "policy-tie.json"
    capture = live_client.collect_audit_capture()
    capture.save(path)
    replay = AuditCapture.load(path)
    auditor = replay.to_auditor()
    results = auditor.policy_priority_tie_consequences()
    selections = {
        row.kind: row
        for row in auditor.policy_inventory().selections
        if row.resource.vhost == live_vhost and row.resource.name == queue_name
    }
    after = {row.tie.first.id.kind: row for row in results if row.tie.first.id.vhost == live_vhost}
    assert after.keys() == before.keys() == selections.keys()
    for kind, row in after.items():
        assert row.differences == before[kind].differences
        assert row.tie.first.priority == row.tie.second.priority == 1.5
        selection = selections[kind]
        assert selection.policy_name in {"a", "b"}
        assert row.first_selected_resources == ((selection.resource,) if selection.policy_name == "a" else ())
        assert row.second_selected_resources == ((selection.resource,) if selection.policy_name == "b" else ())
    assert (
        results
        == capture.to_auditor().policy_priority_tie_consequences()
        == auditor.audit().policy_priority_tie_consequences
    )


@pytest.mark.live
def test_supplemented_queue_policies_survive_replay(
    live_client: RabbitMQClient, live_vhost: str, tmp_path: Path
) -> None:
    live_client.policies.create(
        "work-limit",
        PolicyRequest(
            pattern="^work", priority=1, apply_to=PolicyApplyTo.QUEUES, definition=PolicyDefinition(max_length=10)
        ),
    )
    live_client.operator_policies.create(
        "work-cap",
        OperatorPolicyRequest(
            pattern="^work",
            priority=1,
            apply_to=OperatorPolicyApplyTo.QUEUES,
            definition=PolicyDefinition(max_length=5),
        ),
    )
    for name in ("work-a", "work-b"):
        live_client.queues.create(name, QueueRequest(arguments=QuorumQueueRequest()))

    path = tmp_path / "supplemented.json"
    live_client.collect_audit_capture(page_size=1, supplement_queue_policies=True).save(path)
    capture = AuditCapture.load(path)
    assert capture.manifest.schema_version == 2
    auditor = capture.to_auditor()
    assert {
        (row.resource.name, row.kind): row.policy_name
        for row in auditor.policy_inventory().selections
        if row.resource.vhost == live_vhost and row.resource.name in {"work-a", "work-b"}
    } == {
        (name, kind): policy
        for name in ("work-a", "work-b")
        for kind, policy in ((PolicyKind.REGULAR, "work-limit"), (PolicyKind.OPERATOR, "work-cap"))
    }
    assert {
        row.queue.name: row.configuration.max_length.value
        for row in auditor.queue_limits()
        if row.queue.vhost == live_vhost
    } == {"work-a": 5, "work-b": 5}


@pytest.mark.live
def test_stream_ignores_mixed_queue_policies_in_definitions_only_audit(
    live_client: RabbitMQClient, live_vhost: str
) -> None:
    live_client.policies.create(
        "mixed-regular",
        PolicyRequest(
            pattern="^history$",
            priority=1,
            apply_to=PolicyApplyTo.QUEUES,
            definition=PolicyDefinition(dead_letter_exchange="parking", max_length_bytes=100_000),
        ),
    )
    live_client.operator_policies.create(
        "mixed-operator",
        OperatorPolicyRequest(
            pattern="^history$",
            priority=1,
            apply_to=OperatorPolicyApplyTo.QUEUES,
            definition=PolicyDefinition(message_ttl=60_000, max_length_bytes=50_000),
        ),
    )
    live_client.queues.create("history", QueueRequest(arguments=StreamQueueRequest(max_length_bytes=1_000_000)))
    observed = live_client.queues.get("history")
    assert observed.policy is None
    assert observed.operator_policy is None

    auditor = ClusterAuditor(live_client.admin.export_definitions())
    (history,) = (row for row in auditor.stream_retention() if row.queue.vhost == live_vhost)
    assert history.stream_max_length_bytes.value == 1_000_000
    assert not any(edge.source == history.queue for edge in auditor.topology.edges)


@pytest.mark.live
def test_tie_consequences_exclude_streams_when_a_policy_includes_message_ttl(
    live_client: RabbitMQClient, live_vhost: str, tmp_path: Path
) -> None:
    pattern = "^history$"
    live_client.policies.create(
        "bytes-a",
        PolicyRequest(
            pattern=pattern,
            priority=10,
            apply_to=PolicyApplyTo.ALL,
            definition=PolicyDefinition(max_length_bytes=100000, message_ttl=60000),
        ),
    )
    live_client.queues.create("history", QueueRequest(arguments=StreamQueueRequest()))
    assert live_client.queues.get("history").policy is None
    live_client.policies.create(
        "bytes-b",
        PolicyRequest(
            pattern=pattern,
            priority=10,
            apply_to=PolicyApplyTo.QUEUES,
            definition=PolicyDefinition(max_length_bytes=200000),
        ),
    )
    wait_for(lambda: live_client.queues.get("history").policy == "bytes-b", "stream selects byte-only policy")

    path = tmp_path / "mixed-scope-priority-tie.json"
    live_client.collect_audit_capture().save(path)
    auditor = AuditCapture.load(path).to_auditor()
    (result,) = (row for row in auditor.policy_priority_tie_consequences() if row.tie.first.id.vhost == live_vhost)
    assert (result.tie.first.id.name, result.tie.second.id.name) == ("bytes-a", "bytes-b")
    assert result.differences == (
        PolicySettingDifference("max-length-bytes", 100000, 200000, ("classic", "quorum")),
        PolicySettingDifference("message-ttl", 60000, None, ("classic", "quorum")),
    )
    assert result.first_selected_resources == ()
    assert [queue.name for queue in result.second_selected_resources] == ["history"]
    assert auditor.audit().policy_priority_tie_consequences == auditor.policy_priority_tie_consequences()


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
