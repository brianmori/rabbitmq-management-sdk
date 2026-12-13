"""Check concrete permission explanations against native AMQP on disposable brokers."""

from __future__ import annotations

import json
import os
import subprocess
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from rabbitmq_management_sdk import (
    BindingRequest,
    ClassicQueueRequest,
    ClusterAuditor,
    ExchangeRequest,
    NotFoundError,
    QueueRequest,
)
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import (
    NodeId,
    NodeKind,
    PermissionCheckStatus,
    PermissionOperationApplicability,
    PermissionOperationBatch,
    PermissionOperationGap,
    PermissionOperationQuestion,
    PermissionOperationStatus,
    PublicationQueueStatus,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.conftest import RabbitSettings
    from tests.shared.live_broker import ManagementAPI

    from rabbitmq_management_sdk import RabbitMQClient
    from rabbitmq_management_sdk.topology import PermissionOperationResult

pytestmark = pytest.mark.live


@pytest.fixture
def principal(management_api: ManagementAPI, rabbit_config: RabbitSettings) -> Iterator[tuple[str, str]]:
    container = os.getenv("RABBIT_TEST_CONTAINER")
    if container is None:
        pytest.skip("Native permission checks require the disposable Compose live-test recipe")
    username = f"sdk-permissions-{uuid4().hex}"
    management_api.request("PUT", f"users/{username}", {"password": rabbit_config.password, "tags": ""})
    try:
        yield container, username
    finally:
        with suppress(NotFoundError):
            management_api.request("DELETE", f"users/{username}")


def _probe(principal: tuple[str, str], vhost: str, questions: tuple[PermissionOperationQuestion, ...]) -> list[str]:
    container, username = principal

    def octets(value: str) -> str:
        return json.dumps(list(value.encode("utf-8")))

    commands = [
        "{" + ",".join(map(octets, (q.operation, q.exchange or "", q.queue or "", q.routing_key or ""))) + "}"
        for q in questions
    ]
    head = f"Vhost = {octets(vhost)}, Username = {octets(username)}, Operations = [{','.join(commands)}], "
    source = Path(__file__).with_name("check_permission_operations.erl").read_text(encoding="utf-8")
    completed = subprocess.run(
        ["docker", "exec", container, "rabbitmqctl", "-q", "eval", head + source],
        capture_output=True,
        text=True,
        timeout=55,
        check=False,
    )
    lines = [
        line.removeprefix("operation-results ")
        for line in completed.stdout.splitlines()
        if line.startswith("operation-results ")
    ]
    if completed.returncode != 0 or len(lines) != 1:
        pytest.fail("Disposable broker could not complete the AMQP permission probe", pytrace=False)
    return lines[0].split()


def _evaluate(
    principal: tuple[str, str],
    live_client: RabbitMQClient,
    batch: PermissionOperationBatch,
    expected: list[str],
) -> tuple[ClusterAuditor, tuple[PermissionOperationResult, ...]]:
    auditor = _auditor(live_client, live_client.admin.export_definitions())
    results = auditor.explain_permission_operations(batch)
    actual = _probe(principal, batch.questions[0].vhost, batch.questions)
    assert actual == expected
    for result, observed in zip(results, actual, strict=True):
        if result.applicability == PermissionOperationApplicability.INAPPLICABLE:
            assert observed == "refused"
        else:
            assert result.status == (
                PermissionOperationStatus.PASS if observed == "accepted" else PermissionOperationStatus.FAIL
            ), (result.question.operation, result.gaps)
    return auditor, results


def _auditor(client: RabbitMQClient, definitions: ClusterDefinitionsResponse) -> ClusterAuditor:
    return ClusterAuditor(
        definitions,
        queues=client.queues.list_all(disable_stats=True),
        exchanges=client.exchanges.list_all(disable_stats=True),
    )


def test_native_topic_publish_consume_and_both_bind_resources(
    principal: tuple[str, str], live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    _, username = principal
    live_client.exchanges.create("events", ExchangeRequest(type="topic"))
    for name in ("events", "sink"):
        live_client.queues.create(name, QueueRequest(arguments=ClassicQueueRequest()))
    ordinary = f"permissions/{live_vhost}/{username}"
    topic = f"topic-permissions/{live_vhost}/{username}"
    management_api.request("PUT", ordinary, {"configure": "", "write": "^events$", "read": "^events$"})
    pattern = r"^payments\.created$"
    management_api.request("PUT", topic, {"exchange": "events", "write": pattern, "read": pattern})
    publish = PermissionOperationQuestion(
        username, live_vhost, "basic.publish", "events", routing_key="payments.refunded"
    )
    consume = PermissionOperationQuestion(username, live_vhost, "basic.consume", queue="events")
    bind = PermissionOperationQuestion(username, live_vhost, "queue.bind", "events", "events", "payments.created")
    batch = PermissionOperationBatch(
        "amqp091",
        "rabbit_auth_backend_internal",
        (
            publish,
            replace(publish, routing_key="payments.created"),
            consume,
            bind,
            replace(bind, routing_key="payments.refunded"),
            replace(bind, queue="sink"),
        ),
    )
    before, findings = _evaluate(
        principal, live_client, batch, ["refused", "accepted", "accepted", "accepted", "refused", "refused"]
    )
    assert findings[0].checks[1].status == PermissionCheckStatus.NO_MATCH
    assert findings[-1].checks[0].status == PermissionCheckStatus.NO_MATCH
    assert findings[-1].checks[1].status == PermissionCheckStatus.MATCH

    management_api.request("PUT", topic, {"exchange": "events", "write": "", "read": ""})
    empty_keys = replace(batch, questions=(replace(publish, routing_key=""), publish, replace(bind, routing_key="")))
    _, (empty, nonempty, _) = _evaluate(principal, live_client, empty_keys, ["accepted", "refused", "accepted"])
    assert empty.checks[1].pattern == nonempty.checks[1].pattern == ""

    management_api.request("DELETE", f"{topic}/events")
    single = replace(batch, questions=(publish,))
    after, (allowed,) = _evaluate(principal, live_client, single, ["accepted"])
    assert allowed.checks[1].status == PermissionCheckStatus.NO_ADDITIONAL_TOPIC_GRANT
    identity = before.cluster_id or after.cluster_id or "disposable-permission-broker"
    (delta,) = before.compare(after, cluster_id=identity, permission_operations=single).permission_operations
    assert delta.changed is True
    omitted = after.definitions.model_dump(by_alias=True, exclude_unset=True, exclude={"topic_permissions"})
    incomplete = _auditor(live_client, ClusterDefinitionsResponse.model_validate(omitted))
    (unknown,) = incomplete.explain_permission_operations(single)
    assert unknown.status == PermissionOperationStatus.UNDETERMINED
    assert unknown.gaps == (PermissionOperationGap.TOPIC_PERMISSIONS_NOT_CAPTURED,)

    management_api.request("PUT", ordinary, {"configure": "", "write": "^events$", "read": ""})
    _, (bind_denied, consume_denied) = _evaluate(
        principal, live_client, replace(batch, questions=(bind, consume)), ["refused", "refused"]
    )
    assert bind_denied.checks[0].status == PermissionCheckStatus.MATCH
    assert bind_denied.checks[1].status == consume_denied.checks[0].status == PermissionCheckStatus.NO_MATCH
    management_api.request("PUT", ordinary, {"configure": "", "write": "", "read": "^events$"})
    _, (publish_denied,) = _evaluate(principal, live_client, single, ["refused"])
    assert publish_denied.checks[0].status == PermissionCheckStatus.NO_MATCH
    assert publish_denied.checks[1].status == PermissionCheckStatus.NO_ADDITIONAL_TOPIC_GRANT


def test_native_default_and_internal_exchange_guards(
    principal: tuple[str, str], live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    _, username = principal
    live_client.exchanges.create("hidden", ExchangeRequest(type="direct", internal=True))
    live_client.queues.create("events", QueueRequest(arguments=ClassicQueueRequest()))
    ordinary = f"permissions/{live_vhost}/{username}"
    default = PermissionOperationQuestion(username, live_vhost, "basic.publish", "", routing_key="events")
    hidden = replace(default, exchange="hidden")
    bind = PermissionOperationQuestion(username, live_vhost, "queue.bind", "hidden", "events", "events")
    batch = PermissionOperationBatch("amqp091", "rabbit_auth_backend_internal", (default, hidden))
    management_api.request("PUT", ordinary, {"configure": "", "write": r"^amq\.default$", "read": ".*"})
    _, (to_default, to_hidden) = _evaluate(principal, live_client, batch, ["accepted", "refused"])
    assert to_default.checks[0].subject == "amq.default"
    assert to_hidden.checks[0].status == PermissionCheckStatus.NO_MATCH
    assert to_hidden.status == PermissionOperationStatus.FAIL
    management_api.request("PUT", ordinary, {"configure": "", "write": ".*", "read": ".*"})
    guarded = replace(batch, questions=(hidden, bind, replace(bind, exchange="")))
    _, (to_hidden, _, bind_default) = _evaluate(principal, live_client, guarded, ["refused", "accepted", "refused"])
    assert to_hidden.checks[0].status == bind_default.checks[0].status == PermissionCheckStatus.MATCH
    assert to_hidden.status == bind_default.status == PermissionOperationStatus.UNDETERMINED


def test_native_bind_with_utf8_queue_keeps_exchange_check(
    principal: tuple[str, str], live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    _, username = principal
    live_client.exchanges.create("events", ExchangeRequest(type="topic"))
    live_client.queues.create("café", QueueRequest(arguments=ClassicQueueRequest()))
    bind = PermissionOperationQuestion(username, live_vhost, "queue.bind", "events", "café", "payments.refunded")
    batch = PermissionOperationBatch("amqp091", "rabbit_auth_backend_internal", (bind,))
    ordinary = f"permissions/{live_vhost}/{username}"
    management_api.request("PUT", ordinary, {"configure": "", "write": ".*", "read": "^other$"})
    _, (refused,) = _evaluate(principal, live_client, batch, ["refused"])
    assert refused.checks[0].gaps == (PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME,)
    assert refused.checks[1].status == PermissionCheckStatus.NO_MATCH
    assert refused.checks[2].status == PermissionCheckStatus.NO_ADDITIONAL_TOPIC_GRANT

    management_api.request("PUT", ordinary, {"configure": "", "write": ".*", "read": "^events$"})
    auditor = _auditor(live_client, live_client.admin.export_definitions())
    (result,) = auditor.explain_permission_operations(batch)
    assert _probe(principal, live_vhost, batch.questions) == ["accepted"]
    assert result.status == PermissionOperationStatus.UNDETERMINED
    assert result.checks[0].gaps == (PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME,)
    assert result.checks[1].status == PermissionCheckStatus.MATCH


def test_native_utf8_topic_exchange_checks_the_key(
    principal: tuple[str, str], live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    _, username = principal
    live_client.exchanges.create("café", ExchangeRequest(type="topic"))
    live_client.queues.create("sink", QueueRequest(arguments=ClassicQueueRequest()))
    management_api.request(
        "PUT", f"permissions/{live_vhost}/{username}", {"configure": "", "write": ".*", "read": ".*"}
    )
    management_api.request(
        "PUT", f"topic-permissions/{live_vhost}/{username}", {"exchange": "café", "write": "^ok$", "read": "^ok$"}
    )
    publish = PermissionOperationQuestion(username, live_vhost, "basic.publish", "café", routing_key="other")
    bind = PermissionOperationQuestion(username, live_vhost, "queue.bind", "café", "sink", "other")
    batch = PermissionOperationBatch(
        "amqp091",
        "rabbit_auth_backend_internal",
        (publish, replace(publish, routing_key="ok"), bind, replace(bind, routing_key="ok")),
    )
    auditor = _auditor(live_client, live_client.admin.export_definitions())
    assert _probe(principal, live_vhost, batch.questions) == ["refused", "accepted", "refused", "accepted"]
    results = auditor.explain_permission_operations(batch)
    assert [result.status for result in results] == [
        PermissionOperationStatus.FAIL,
        PermissionOperationStatus.UNDETERMINED,
        PermissionOperationStatus.FAIL,
        PermissionOperationStatus.UNDETERMINED,
    ]
    assert [result.checks[-1].status for result in results] == [
        PermissionCheckStatus.NO_MATCH,
        PermissionCheckStatus.MATCH,
        PermissionCheckStatus.NO_MATCH,
        PermissionCheckStatus.MATCH,
    ]
    for result in results:
        assert result.resources[-1].captured and result.resources[-1].internal is False
        assert result.checks[-2].gaps == (PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME,)
        assert result.checks[-1].gaps == ()


def test_native_publication_reachability_with_route_and_grant_changes(
    principal: tuple[str, str], live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    _, username = principal
    live_client.exchanges.create("events", ExchangeRequest(type="topic"))
    for name in ("orders", "archive"):
        live_client.queues.create(name, QueueRequest(arguments=ClassicQueueRequest()))
    management_api.request("PUT", f"permissions/{live_vhost}/{username}", {"configure": "", "write": ".*", "read": ""})
    topic = f"topic-permissions/{live_vhost}/{username}"
    management_api.request("PUT", topic, {"exchange": "events", "write": r"^order\.created$", "read": ""})
    binding = BindingRequest(routing_key="order.created")
    live_client.bindings.create_exchange_to_queue("events", "orders", binding)
    publish = PermissionOperationQuestion(username, live_vhost, "basic.publish", "events", routing_key="order.created")
    batch = PermissionOperationBatch("amqp091", "rabbit_auth_backend_internal", (publish,))

    before = live_client.collect_audit_capture().to_auditor()
    assert _probe(principal, live_vhost, batch.questions) == ["accepted"]
    management_api.delivered(live_vhost, "orders", "permission test")
    assert management_api.messages(live_vhost, "archive") == []

    live_client.bindings.create_exchange_to_queue("events", "archive", binding)
    after = live_client.collect_audit_capture().to_auditor()
    mapping = before.cluster_id or after.cluster_id or "disposable-publication-broker"
    changed = before.compare(after, cluster_id=mapping, publication_reachability=batch)
    (result,) = changed.publication_reachability
    assert result.before.permission == result.after.permission
    assert tuple(queue.name for queue in result.gained) == ("archive",)
    assert not changed.permissions.changed and not changed.topic_permissions.changed
    assert _probe(principal, live_vhost, batch.questions) == ["accepted"]
    for queue in ("orders", "archive"):
        management_api.delivered(live_vhost, queue, "permission test")

    default = replace(batch, questions=(replace(publish, exchange="", routing_key="orders"),))
    (implicit,) = after.publication_reachability(default)
    assert tuple(queue.name for queue in implicit.reachable_queues) == ("orders",)
    assert _probe(principal, live_vhost, default.questions) == ["accepted"]
    management_api.delivered(live_vhost, "orders", "permission test")
    assert management_api.messages(live_vhost, "archive") == []

    management_api.request("PUT", topic, {"exchange": "events", "write": r"^order\.paid$", "read": ""})
    denied = live_client.collect_audit_capture().to_auditor()
    (revoked,) = after.compare(denied, cluster_id=mapping, publication_reachability=batch).publication_reachability
    assert revoked.after.established_destinations == revoked.before.reachable_queues == revoked.lost
    assert revoked.after.permission.status == PermissionOperationStatus.FAIL
    assert _probe(principal, live_vhost, batch.questions) == ["refused"]
    assert all(management_api.messages(live_vhost, queue) == [] for queue in ("orders", "archive"))


def test_native_publication_to_first_and_last_binding_of_observed_origin(
    principal: tuple[str, str], live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    _, username = principal
    live_client.queues.create("orders", QueueRequest(arguments=ClassicQueueRequest()))
    management_api.request(
        "PUT", f"permissions/{live_vhost}/{username}", {"configure": "", "write": r"^amq\.topic$", "read": ""}
    )
    publish = PermissionOperationQuestion(
        username, live_vhost, "basic.publish", "amq.topic", routing_key="order.created"
    )
    batch = PermissionOperationBatch("amqp091", "rabbit_auth_backend_internal", (publish,))

    before = live_client.collect_audit_capture().to_auditor()
    origin = NodeId(live_vhost, "amq.topic", NodeKind.EXCHANGE, before.cluster_id)
    queue = NodeId(live_vhost, "orders", NodeKind.QUEUE, before.cluster_id)
    assert origin not in before.topology.all_node_ids
    (initial,) = before.publication_reachability(batch)
    assert initial.permission.status == PermissionOperationStatus.PASS
    assert initial.status_for(queue) == PublicationQueueStatus.UNREACHABLE
    assert _probe(principal, live_vhost, batch.questions) == ["accepted"]
    assert management_api.messages(live_vhost, "orders") == []

    binding = live_client.bindings.create_exchange_to_queue(
        "amq.topic", "orders", BindingRequest(routing_key="order.created")
    )
    bound = live_client.collect_audit_capture().to_auditor()
    identity = before.cluster_id or "disposable-observed-exchange"
    mapped_queue = replace(queue, cluster_id=identity)
    (gain,) = before.compare(bound, cluster_id=identity, publication_reachability=batch).publication_reachability
    assert gain.gained == (mapped_queue,)
    assert _probe(principal, live_vhost, batch.questions) == ["accepted"]
    management_api.delivered(live_vhost, "orders", "permission test")

    live_client.bindings.delete_exchange_to_queue("amq.topic", "orders", binding.properties_key)
    after = live_client.collect_audit_capture().to_auditor()
    assert origin not in after.topology.all_node_ids
    (loss,) = bound.compare(after, cluster_id=identity, publication_reachability=batch).publication_reachability
    assert loss.lost == (mapped_queue,)
    assert _probe(principal, live_vhost, batch.questions) == ["accepted"]
    assert management_api.messages(live_vhost, "orders") == []
