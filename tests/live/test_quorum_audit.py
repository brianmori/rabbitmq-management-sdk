"""Quorum audit compatibility on the pinned disposable RabbitMQ brokers."""

from __future__ import annotations

from time import monotonic
from typing import TYPE_CHECKING

import pytest
from tests.shared.live_broker import wait_for

from rabbitmq_management_sdk import (
    ClassicQueueRequest,
    ClusterAuditor,
    DeadLetterStrategy,
    ExchangeRequest,
    OverflowBehaviour,
    PolicyApplyTo,
    PolicyDefinition,
    PolicyRequest,
    QueueRequest,
    QuorumQueueRequest,
    RabbitMQClient,
)
from rabbitmq_management_sdk.topology import (
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    NodeId,
    NodeKind,
    PolicyCondition,
    PolicyContract,
    QuorumConfigurationIssue,
    RoutingVerdict,
)

if TYPE_CHECKING:
    from tests.conftest import RabbitSettings
    from tests.shared.live_broker import ManagementAPI

pytestmark = pytest.mark.live


def test_quorum_audit_records_version_semantics_and_uncaptured_global_defaults(live_client: RabbitMQClient) -> None:
    live_client.queues.create("work", QueueRequest(arguments=QuorumQueueRequest(delivery_limit=-1)))
    auditor = ClusterAuditor(
        live_client.admin.export_definitions(),
        queues=live_client.queues.list_all(disable_stats=True),
        exchanges=live_client.exchanges.list_all(disable_stats=True),
    )
    (result,) = auditor.quorum_delivery_configuration()
    config = result.configuration
    assert config.delivery_limit.value == -1
    expected_count_basis = {"4.2.9": "acquired", "4.3.9": "failed", "4.4.2": "failed"}
    assert config.delivery_count_basis.value == expected_count_basis[str(live_client.version)]
    assert config.effective_dead_letter_strategy.value == "disabled"
    assert not result.issues
    if live_client.version.minor == 2:
        assert config.delayed_retry_type.status == ConfigurationStatus.NOT_APPLICABLE
        assert config.consumer_timeout.status == ConfigurationStatus.NOT_APPLICABLE
    else:
        assert config.delayed_retry_type.value == "disabled"
        assert config.consumer_timeout.uncertainties == (ConfigurationUncertainty.BROKER_DEFAULT_NOT_CAPTURED,)
    assert auditor.audit().quorum_delivery_configuration == (result,)


def test_delivery_limit_distinguishes_acquisitions_from_failures(
    live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    live_client.queues.create("parking", QueueRequest(arguments=ClassicQueueRequest()))
    live_client.queues.create(
        "work",
        QueueRequest(
            arguments=QuorumQueueRequest(delivery_limit=1, dead_letter_exchange="", dead_letter_routing_key="parking")
        ),
    )
    assert management_api.publish(live_vhost, "amq.default", "work", "counting-probe")

    def return_message(ackmode: str) -> None:
        (message,) = wait_for(
            lambda: management_api.messages(live_vhost, "work", ackmode=ackmode),
            f"work delivery for {ackmode}",
        )
        assert message["payload"] == "counting-probe"

    # This mode returns a delivery with basic.nack; basic.reject marks failure.
    return_message("ack_requeue_true")
    return_message("ack_requeue_true")
    if str(live_client.version) in {"4.3.9", "4.4.2"}:
        # Acquisitions have crossed the limit; the message still needs two failed returns.
        return_message("reject_requeue_true")
        return_message("reject_requeue_true")
    parking = management_api.delivered(live_vhost, "parking", "counting-probe")
    assert parking["properties"]["headers"]["x-death"][0]["reason"] == "delivery_limit"
    assert management_api.messages(live_vhost, "work") == []


def test_delivery_limit_policy_changes_on_existing_queue(
    rabbit_config: RabbitSettings, live_vhost: str, management_api: ManagementAPI
) -> None:
    with RabbitMQClient(rabbit_config.client_config(virtual_host=live_vhost, strict=True)) as client:
        client.queues.create("parking", QueueRequest(arguments=ClassicQueueRequest()))

        def declare_source(name: str, limit: int | None) -> None:
            client.queues.create(
                name,
                QueueRequest(
                    arguments=QuorumQueueRequest(
                        delivery_limit=limit, dead_letter_exchange="", dead_letter_routing_key="parking"
                    )
                ),
            )

        def check_audit(name: str, policy_limit: int | None, argument: int | None = None) -> ClusterAuditor:
            def selected() -> bool:
                queue = client.queues.get(name, disable_stats=True)
                effective = queue.effective_policy_definition
                return (queue.policy or None, effective.delivery_limit if effective else None) == (
                    "limit" if policy_limit is not None else None,
                    policy_limit,
                )

            wait_for(selected, f"{name} to select delivery-limit policy value {policy_limit}", timeout=15)
            definitions = client.admin.export_definitions()
            declared = next(queue for queue in definitions.queues if (queue.vhost, queue.name) == (live_vhost, name))
            wire_arguments = declared.arguments.model_dump()
            if argument is None:
                # Strict mode includes the request model's default 20 unless explicitly set to None.
                assert "x-delivery-limit" not in wire_arguments
            else:
                assert wire_arguments["x-delivery-limit"] == argument
            auditor = ClusterAuditor(
                definitions,
                queues=client.queues.list_all(disable_stats=True),
                exchanges=client.exchanges.list_all(disable_stats=True),
            )
            (result,) = (
                item
                for item in auditor.quorum_delivery_configuration()
                if item.queue.vhost == live_vhost and item.queue.name == name
            )
            limit = result.configuration.delivery_limit
            expected = argument if argument is not None else policy_limit
            assert limit.status == ConfigurationStatus.KNOWN
            assert limit.value == (20 if expected is None else expected)
            if expected is None:
                assert limit.evidence == (
                    ConfigurationEvidence(ConfigurationSource.BROKER_DEFAULT, "delivery-limit", 20),
                )
            if policy_limit is not None:
                policy_evidence = ConfigurationEvidence(
                    ConfigurationSource.REGULAR_POLICY, "delivery-limit", policy_limit, "limit"
                )
                assert policy_evidence in limit.evidence
            if argument is not None:
                argument_evidence = ConfigurationEvidence(
                    ConfigurationSource.QUEUE_ARGUMENT, "x-delivery-limit", argument
                )
                assert argument_evidence in limit.evidence
            return auditor

        def set_limit(limit: int) -> None:
            client.policies.create(
                "limit",
                PolicyRequest(
                    pattern="^(work|conflicting)$",
                    priority=1,
                    apply_to=PolicyApplyTo.QUORUM_QUEUES,
                    definition=PolicyDefinition(delivery_limit=limit),
                ),
            )

        declare_source("work", None)
        check_audit("work", None)
        _probe_delivery_limit(management_api, live_vhost, "work", "before-policy", 20)

        set_limit(3)
        finite = check_audit("work", 3)
        _probe_delivery_limit(management_api, live_vhost, "work", "finite-policy", 3)

        declare_source("conflicting", 1)
        check_audit("conflicting", 3, argument=1)
        _probe_delivery_limit(management_api, live_vhost, "conflicting", "conflicting-argument", 1)

        set_limit(-1)
        unlimited = check_audit("work", -1)
        _check_limit_comparison(finite, unlimited, live_vhost)
        _probe_delivery_limit(management_api, live_vhost, "work", "unlimited-policy", -1)

        client.policies.delete("limit")
        check_audit("work", None)
        _probe_delivery_limit(management_api, live_vhost, "work", "after-removal", 20)


def _check_limit_comparison(finite: ClusterAuditor, unlimited: ClusterAuditor, vhost: str) -> None:
    contract = PolicyContract(
        "bounded deliveries", NodeId(vhost, "work", NodeKind.QUEUE), (PolicyCondition.delivery_limit_at_most(3),)
    )
    comparison = finite.compare(
        unlimited,
        cluster_id=finite.cluster_id or unlimited.cluster_id or f"disposable-{vhost}",
        before_vhosts=[vhost],
        after_vhosts=[vhost],
        policy_contracts=[contract],
    )
    assert comparison.policy_selections.changed == ()
    assert [
        (row.queue.name, row.setting, row.before.value, row.after.value)
        for row in comparison.effective_queue_settings.changed
    ] == [("work", "delivery_limit", 3, -1)]
    (outcome,) = comparison.policy_contracts
    assert outcome.before.verdict is RoutingVerdict.SATISFIED
    assert outcome.after.verdict is RoutingVerdict.VIOLATED


def _probe_delivery_limit(api: ManagementAPI, vhost: str, queue: str, payload: str, limit: int) -> None:
    assert api.publish(vhost, "amq.default", queue, payload)
    deadline = monotonic() + 20

    def receive(ackmode: str, failures: int) -> None:
        remaining = deadline - monotonic()
        assert remaining > 0, f"{payload} delivery probe exceeded its deadline"
        (message,) = wait_for(
            lambda: api.messages(vhost, queue, ackmode=ackmode),
            f"{payload} on {queue} after {failures} failed deliveries",
            timeout=remaining,
        )
        assert message["payload"] == payload
        assert message["properties"].get("headers", {}).get("x-delivery-count", 0) == failures

    # basic.reject counts on all pins. The existing basic.nack test covers
    # the separate acquisition-only behavior on 4.3 and later.
    failures = limit + 1 if limit >= 0 else 22
    for count in range(failures):
        receive("reject_requeue_true", count)

    if limit < 0:
        receive("ack_requeue_false", failures)
        assert api.messages(vhost, "parking") == []
    else:
        parking = api.delivered(vhost, "parking", payload, timeout=max(0, deadline - monotonic()))
        (death,) = parking["properties"]["headers"]["x-death"]
        assert (death["queue"], death["reason"], death["count"]) == (queue, "delivery_limit", 1)
    assert api.messages(vhost, queue) == []


def test_audit_reports_broker_dead_letter_and_overflow_fallback(live_client: RabbitMQClient) -> None:
    live_client.exchanges.create("dlx", ExchangeRequest(type="fanout"))
    live_client.policies.create(
        "fallback",
        PolicyRequest(
            pattern="^work$",
            priority=1,
            apply_to=PolicyApplyTo.QUORUM_QUEUES,
            definition=PolicyDefinition(
                dead_letter_exchange="dlx",
                dead_letter_strategy=DeadLetterStrategy.AT_LEAST_ONCE,
                overflow=OverflowBehaviour.REJECT_PUBLISH_DLX,
            ),
        ),
    )
    live_client.queues.create("work", QueueRequest(arguments=QuorumQueueRequest()))
    auditor = ClusterAuditor(
        live_client.admin.export_definitions(),
        queues=live_client.queues.list_all(disable_stats=True),
        exchanges=live_client.exchanges.list_all(disable_stats=True),
    )
    (result,) = auditor.quorum_delivery_configuration()
    assert result.configuration.overflow.value == "drop-head"
    assert result.configuration.dead_letter_strategy.value == "at-least-once"
    assert result.configuration.effective_dead_letter_strategy.value == "at-most-once"
    assert QuorumConfigurationIssue.AT_LEAST_ONCE_FALLBACK in result.issues
    contract = PolicyContract(
        "required strategy", result.queue, (PolicyCondition.dead_letter_strategy_is(DeadLetterStrategy.AT_LEAST_ONCE),)
    )
    (outcome,) = auditor.evaluate_policy_contracts([contract])
    assert outcome.verdict is RoutingVerdict.VIOLATED
    assert outcome.conditions[0].evidence == result.configuration.effective_dead_letter_strategy
