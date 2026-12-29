"""Integration tests for regular and operator policy managers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2
import pytest

from rabbitmq_management_sdk import NotFoundError, RabbitMQError
from rabbitmq_management_sdk.http_adapter.httpx2 import Httpx2Adapter
from rabbitmq_management_sdk.resources.v4.common import DelayedRetryType
from rabbitmq_management_sdk.resources.v4.policies.schemas import (
    OperatorPolicyApplyTo,
    OperatorPolicyRequest,
    OperatorPolicyResponse,
    PolicyApplyTo,
    PolicyDefinition,
    PolicyRequest,
    PolicyResponse,
)
from rabbitmq_management_sdk.resources.v4.policies.services import (
    OperatorPolicyManager,
    PolicyManager,
)

_CAPTURE_PATH = Path(__file__).parent / "topology_profiles/replay/4.2.9" / "full-export-definitions.json"


@pytest.mark.integration
@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize("operator", [False, True], ids=["regular", "operator"])
@pytest.mark.parametrize("priority", [1, 1.5], ids=["integer", "fractional"])
def test_policy_manager_sends_quorum_configuration_and_priority(
    strict: bool, operator: bool, priority: int | float
) -> None:
    sent: list[dict[str, object]] = []
    endpoint = "operator-policies" if operator else "policies"

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        assert request.url.raw_path == f"/api/{endpoint}/%2F/retry".encode()
        sent.append(json.loads(request.content))
        return httpx2.Response(201)

    definition = PolicyDefinition(
        delayed_retry_type=DelayedRetryType.DISABLED,
        delayed_retry_min=1000,
        delayed_retry_max=30_000,
        consumer_timeout=None if operator else 0,
        consumer_disconnected_timeout=None if operator else 0,
    )
    with _adapter(httpx2.MockTransport(handler)) as adapter:
        if operator:
            OperatorPolicyManager(adapter, "%2F", strict).create(
                "retry",
                OperatorPolicyRequest(
                    pattern="^work$",
                    definition=definition,
                    priority=priority,
                    apply_to=OperatorPolicyApplyTo.QUORUM_QUEUES,
                ),
            )
        else:
            PolicyManager(adapter, "%2F", strict).create(
                "retry",
                PolicyRequest(
                    pattern="^work$", definition=definition, priority=priority, apply_to=PolicyApplyTo.QUORUM_QUEUES
                ),
            )
    expected: dict[str, object] = {
        "delayed-retry-type": "disabled",
        "delayed-retry-min": 1000,
        "delayed-retry-max": 30_000,
    }
    if not operator:
        expected.update({"consumer-timeout": 0, "consumer-disconnected-timeout": 0})
    assert sent == [{"pattern": "^work$", "definition": expected, "priority": priority, "apply-to": "quorum_queues"}]
    assert type(sent[0]["priority"]) is type(priority)


def _adapter(handler: httpx2.MockTransport) -> Httpx2Adapter:
    return Httpx2Adapter(host="localhost", port=15672, transport=handler)


@pytest.mark.integration
def test_regular_policy_manager_crud_and_listing() -> None:
    policy_name = "orders/team?primary#blue"
    encoded_policy_name = "orders%2Fteam%3Fprimary%23blue"
    wire_policy = {
        "vhost": "/",
        "name": policy_name,
        "pattern": "^orders\\.q$",
        "definition": {"dead-letter-exchange": "orders.dlx", "member-placement-tag": "region", "plugin-null": None},
        "priority": 10,
        "apply-to": "queues",
    }
    calls: list[tuple[str, str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.raw_path.decode(), body))
        if request.method == "GET" and request.url.raw_path.endswith(encoded_policy_name.encode()):
            return httpx2.Response(200, json=wire_policy)
        if request.method == "GET":
            return httpx2.Response(200, json=[wire_policy])
        return httpx2.Response(204)

    manager = PolicyManager(
        http_client=_adapter(httpx2.MockTransport(handler)),
        vhost="%2F",
        strict=False,
    )
    request = PolicyRequest(
        pattern="^orders\\.q$",
        definition=PolicyDefinition(dead_letter_exchange="orders.dlx"),
        priority=10,
        apply_to=PolicyApplyTo.QUEUES,
    )

    policy = manager.get(policy_name)
    assert policy.name == policy_name
    assert policy.definition.member_placement_tag == "region"
    assert policy.definition.model_dump() == wire_policy["definition"]
    assert manager.list_by_vhost() == manager.list_all() == [policy]
    manager.create(policy_name, request)
    manager.delete(policy_name)

    assert calls == [
        ("GET", f"/api/policies/%2F/{encoded_policy_name}", None),
        ("GET", "/api/policies/%2F", None),
        ("GET", "/api/policies", None),
        (
            "PUT",
            f"/api/policies/%2F/{encoded_policy_name}",
            {
                "pattern": "^orders\\.q$",
                "definition": {"dead-letter-exchange": "orders.dlx"},
                "priority": 10,
                "apply-to": "queues",
            },
        ),
        ("DELETE", f"/api/policies/%2F/{encoded_policy_name}", None),
    ]


@pytest.mark.integration
def test_operator_policy_manager_uses_operator_endpoints() -> None:
    policy_name = "queue/limit?primary#blue"
    encoded_policy_name = "queue%2Flimit%3Fprimary%23blue"
    wire_policy = {
        "vhost": "policy",
        "name": policy_name,
        "pattern": ".*",
        "definition": {"max-length": 1000, "member-placement-tag": "rack", "member_placement_tag": {"literal": None}},
        "priority": 20,
        "apply-to": "queues",
    }
    calls: list[tuple[str, str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.raw_path.decode(), body))
        if request.method == "GET" and request.url.raw_path.endswith(encoded_policy_name.encode()):
            return httpx2.Response(200, json=wire_policy)
        if request.method == "GET":
            return httpx2.Response(200, json=[wire_policy])
        return httpx2.Response(204)

    manager = OperatorPolicyManager(
        http_client=_adapter(httpx2.MockTransport(handler)),
        vhost="policy",
        strict=True,
    )
    request = OperatorPolicyRequest(
        pattern=".*",
        definition=PolicyDefinition(max_length=1000),
        priority=20,
        apply_to=OperatorPolicyApplyTo.QUEUES,
    )

    policy = manager.get(policy_name)
    assert policy.definition.max_length == 1000
    assert policy.definition.member_placement_tag == "rack"
    assert policy.definition.model_dump() == wire_policy["definition"]
    assert manager.list_by_vhost() == manager.list_all() == [policy]
    manager.create(policy_name, request)
    manager.delete(policy_name)

    assert [call[:2] for call in calls] == [
        ("GET", f"/api/operator-policies/policy/{encoded_policy_name}"),
        ("GET", "/api/operator-policies/policy"),
        ("GET", "/api/operator-policies"),
        ("PUT", f"/api/operator-policies/policy/{encoded_policy_name}"),
        ("DELETE", f"/api/operator-policies/policy/{encoded_policy_name}"),
    ]
    assert calls[3][2] == {
        "pattern": ".*",
        "definition": {"max-length": 1000},
        "priority": 20,
        "apply-to": "queues",
    }


@pytest.mark.integration
@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize("priority", [12, 12.5], ids=["integer", "fractional"])
@pytest.mark.parametrize("byte_limit", [0, 200])
def test_stream_retention_put_preserves_literal_policy_definition_keys(
    strict: bool, priority: int | float, byte_limit: int
) -> None:
    definition = {
        "max-age": "1D",
        "max-length-bytes": 100,
        "queue-leader-locator": "least-leaders",
        "max_age": {"plugin-data": [None, "as captured"]},
        "plugin-null": None,
    }
    scope = {"pattern": r"\Aorders\.eu\z", "apply-to": "streams", "priority": priority}
    calls: list[tuple[str, bytes]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.method, request.url.raw_path))
        if request.url.raw_path == b"/api/queues/team%2Feu/orders.eu?disable_stats=true":
            return httpx2.Response(
                200,
                json={
                    "name": "orders.eu",
                    "vhost": "team/eu",
                    "type": "stream",
                    "durable": True,
                    "auto_delete": False,
                    "node": "rabbit@node",
                    "state": "running",
                    "arguments": {"x-queue-type": "stream"},
                    "policy": "retention%eu",
                },
            )
        if request.method == "GET":
            return httpx2.Response(
                200, json={"name": "retention%eu", "vhost": "team/eu", **scope, "definition": definition}
            )
        assert json.loads(request.content) == {
            **scope,
            "definition": {**definition, "max-age": "7D", "max-length-bytes": byte_limit},
        }
        return httpx2.Response(204)

    with _adapter(httpx2.MockTransport(handler)) as adapter:
        PolicyManager(adapter, "team%2Feu", strict).set_stream_retention(
            "retention%eu", stream_name="orders.eu", max_age="7D", max_length_bytes=byte_limit, priority=priority
        )

    assert calls == [
        ("GET", b"/api/queues/team%2Feu/orders.eu?disable_stats=true"),
        ("GET", b"/api/policies/team%2Feu/retention%25eu"),
        ("PUT", b"/api/policies/team%2Feu/retention%25eu"),
    ]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("max_age", "byte_limit", "priority"),
    [
        pytest.param("7d", 100, 20, id="age"),
        pytest.param(None, 100, 20, id="missing-age"),
        pytest.param("7D", 100, float("inf"), id="priority"),
        pytest.param("7D", -1, 20, id="negative"),
        pytest.param("7D", False, 20, id="false"),
        pytest.param("7D", True, 20, id="true"),
        pytest.param("7D", 1.0, 20, id="float"),
        pytest.param("7D", "100", 20, id="string"),
        pytest.param("7D", None, 20, id="missing-limit"),
    ],
)
def test_stream_retention_rejects_invalid_settings_before_requesting_anything(
    max_age: str, byte_limit: int, priority: int | float
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        pytest.fail(f"Unexpected {request.method} request to {request.url.path}")

    with (
        _adapter(httpx2.MockTransport(handler)) as adapter,
        pytest.raises(RabbitMQError, match="Invalid stream retention settings"),
    ):
        PolicyManager(adapter, "%2F", False).set_stream_retention(
            "retention", stream_name="history", max_age=max_age, max_length_bytes=byte_limit, priority=priority
        )


@pytest.mark.integration
@pytest.mark.parametrize(
    "queue_type,policy_overrides,error,match",
    [
        pytest.param(None, None, NotFoundError, "queue not found", id="missing-stream"),
        pytest.param("classic", None, RabbitMQError, "has type 'classic'", id="classic-queue"),
        pytest.param("quorum", None, RabbitMQError, "has type 'quorum'", id="quorum-queue"),
        pytest.param(
            "stream", {"apply-to": "queues"}, RabbitMQError, "different pattern, scope, or priority", id="scope"
        ),
        pytest.param("stream", {"priority": 10}, RabbitMQError, "different pattern, scope, or priority", id="priority"),
    ],
)
def test_stream_retention_rejects_incompatible_queue_or_policy_without_put(
    queue_type: str | None, policy_overrides: dict[str, object] | None, error: type[RabbitMQError], match: str
) -> None:
    queue_path = b"/api/queues/%2F/history?disable_stats=true"
    policy_path = b"/api/policies/%2F/retention"
    queue_response = (
        httpx2.Response(404, json={"error": "not_found", "reason": "queue not found"})
        if queue_type is None
        else httpx2.Response(
            200,
            json={
                "name": "history",
                "vhost": "/",
                "type": queue_type,
                "durable": True,
                "auto_delete": False,
                "node": "rabbit@node",
                "state": "running",
                "arguments": {"x-queue-type": queue_type},
            },
        )
    )
    responses = {("GET", queue_path): queue_response}
    if policy_overrides is not None:
        responses["GET", policy_path] = httpx2.Response(
            200,
            json={
                "vhost": "/",
                "name": "retention",
                "pattern": r"\Ahistory\z",
                "apply-to": "streams",
                "priority": 20,
                "definition": {"max-age": "1D"},
                **policy_overrides,
            },
        )
    calls: list[tuple[str, bytes]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        call = (request.method, request.url.raw_path)
        assert call in responses
        calls.append(call)
        return responses[call]

    with _adapter(httpx2.MockTransport(handler)) as adapter, pytest.raises(error, match=match):
        PolicyManager(adapter, "%2F", False).set_stream_retention(
            "retention", stream_name="history", max_age="7D", max_length_bytes=2_000_000, priority=20
        )

    assert calls == list(responses)


@pytest.mark.integration
def test_policy_schemas_accept_captured_rabbitmq_42_definitions() -> None:
    captured = json.loads(_CAPTURE_PATH.read_text())

    regular = [PolicyResponse.model_validate(policy) for policy in captured["policies"]]
    operator = [
        OperatorPolicyResponse.model_validate(
            {
                "vhost": parameter["vhost"],
                "name": parameter["name"],
                **parameter["value"],
            }
        )
        for parameter in captured["parameters"]
        if parameter["component"] == "operator_policy"
    ]

    assert {policy.name for policy in regular} >= {"all-quorum-q", "all-stream", "all-exchanges"}
    assert {policy.name for policy in operator} >= {"all-queues", "classic-queues", "quorum.q"}
    assert next(policy for policy in regular if policy.name == "all-quorum-q").definition.delivery_limit == 30
    assert next(policy for policy in operator if policy.name == "quorum.q").definition.target_group_size == 3232
