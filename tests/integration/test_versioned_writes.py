"""Check broker-version validation through the management client and its HTTP adapter."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx2
import pytest
from pydantic import ValidationError

from rabbitmq_management_sdk import (
    Amqp091ShovelDestination,
    Amqp091ShovelSource,
    Amqp10ShovelSource,
    BadRequestError,
    Config,
    LocalShovelSource,
    OperatorPolicyApplyTo,
    OperatorPolicyRequest,
    PolicyApplyTo,
    PolicyDefinition,
    PolicyRequest,
    QueueRequest,
    QuorumQueueRequest,
    RabbitMQClient,
    RabbitMQError,
    RabbitMQVersion,
    ShovelRequest,
    StreamQueueRequest,
    UnsupportedBrokerFeatureError,
)
from rabbitmq_management_sdk.http_adapter.httpx2 import Httpx2Adapter
from rabbitmq_management_sdk.resources.v4.queues.services import QueueManager

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.integration


@pytest.fixture(
    params=[
        ("4.3.9", None),
        ("4.4.2", None),
        ("4.4.2", RabbitMQVersion.parse("4.4.2")),
    ],
    ids=["4.3.9-discovered", "4.4.2-discovered", "4.4.2-override"],
)
def supported_broker(request: pytest.FixtureRequest) -> tuple[str, RabbitMQVersion | None]:
    version, override = request.param
    return version, override


@contextmanager
def _client(
    version: str, strict: bool, *, version_override: RabbitMQVersion | None = None
) -> Iterator[tuple[RabbitMQClient, list[httpx2.Request]]]:
    calls: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        if request.method == "GET":
            assert request.url.path == "/api/overview"
            return httpx2.Response(200, json={"rabbitmq_version": version})
        assert request.method == "PUT"
        return httpx2.Response(201)

    adapter = Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler))
    config = Config(
        host="localhost",
        username="local-test",
        password="",
        strict=strict,
        version_override=version_override,
    )
    with (
        patch("rabbitmq_management_sdk.client.rabbitmq_client.factory.create_adapter", return_value=adapter),
        RabbitMQClient(config) as client,
    ):
        yield client, calls


def _assert_blocked(error: UnsupportedBrokerFeatureError, feature: str) -> None:
    assert isinstance(error, RabbitMQError)
    assert error.feature == feature
    assert error.broker_version == "4.2.9"
    assert error.minimum_version == "4.3.0"


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize(
    ("feature", "value"),
    [
        ("x-delayed-retry-type", "disabled"),
        ("x-delayed-retry-min", 1_000),
        ("x-delayed-retry-max", 30_000),
        ("x-consumer-disconnected-timeout", 0),
        ("x-consumer-timeout", 120_000),
    ],
)
def test_versioned_quorum_arguments(
    strict: bool, feature: str, value: str | int, supported_broker: tuple[str, RabbitMQVersion | None]
) -> None:
    request = QueueRequest(arguments=QuorumQueueRequest.model_validate({feature: value}))

    version, override = supported_broker
    with _client(version, strict, version_override=override) as (client, calls):
        assert str(client.version) == version
        client.queues.create("versioned", request)
        assert [call.method for call in calls] == (["GET", "PUT"] if override is None else ["PUT"])
        assert calls[-1].url.raw_path == b"/api/queues/%2F/versioned"
        arguments = {"x-queue-type": "quorum", feature: value}
        if strict:
            arguments.update({"x-delivery-limit": 20, "x-overflow": "drop-head"})
        assert json.loads(calls[-1].content) == {"durable": True, "auto_delete": False, "arguments": arguments}


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize(
    ("feature", "value"),
    [
        ("x-delayed-retry-type", "disabled"),
        ("x-delayed-retry-min", 1_000),
        ("x-delayed-retry-max", 30_000),
        ("x-consumer-disconnected-timeout", 0),
    ],
)
def test_queue_manager_rejects_new_quorum_arguments_on_42(strict: bool, feature: str, value: str | int) -> None:
    request = QueueRequest(arguments=QuorumQueueRequest.model_validate({feature: value}))
    with _client("4.2.9", strict) as (client, calls):
        with pytest.raises(UnsupportedBrokerFeatureError) as raised:
            client.queues.create("versioned", request)
        _assert_blocked(raised.value, feature)
        assert [(call.method, call.url.path) for call in calls] == [("GET", "/api/overview")]


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize("kind", ["classic", "stream"])
def test_legacy_queue_timeout_is_rejected_on_newer_brokers(
    strict: bool, kind: str, supported_broker: tuple[str, RabbitMQVersion | None]
) -> None:
    wire = {"x-queue-type": kind, "x-consumer-timeout": 120_000}
    request = QueueRequest.model_validate({"arguments": wire})
    with _client("4.2.9", strict) as (client, calls):
        client.queues.create("timed", request)

    if strict and kind == "classic":
        wire["x-overflow"] = "drop-head"
    assert [call.method for call in calls] == ["GET", "PUT"]
    assert json.loads(calls[1].content) == {"durable": True, "auto_delete": False, "arguments": wire}

    version, override = supported_broker
    with _client(version, strict, version_override=override) as (client, calls):
        with pytest.raises(UnsupportedBrokerFeatureError, match=rf"x-consumer-timeout.*{kind}") as raised:
            client.queues.create("timed", request)
        assert raised.value.broker_version == version
        assert raised.value.removed_in == "4.3.0"
    assert [(call.method, call.url.path) for call in calls] == ([("GET", "/api/overview")] if override is None else [])


def test_listing_queues_by_user_is_rejected_before_get_on_42() -> None:
    with _client("4.2.9", strict=False) as (client, calls):
        with pytest.raises(UnsupportedBrokerFeatureError) as raised:
            client.queues.list_by_user("owner")
        _assert_blocked(raised.value, "queues.list_by_user")

    assert [call.url.path for call in calls] == ["/api/overview"]


@pytest.mark.parametrize("version", ["4.2.9", "4.3.9", "4.4.2"])
@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize(
    "limits",
    [
        {"x-max-length-bytes": 8192, "x-message-ttl": 80_000, "x-expires": 600_000},
        {"x-max-length-bytes": 0, "x-message-ttl": 0, "x-expires": None},
    ],
    ids=["configured", "zero-and-omitted"],
)
def test_supported_brokers_receive_quorum_limits_in_exact_put_json(
    version: str, strict: bool, limits: dict[str, int | None]
) -> None:
    request = QueueRequest.model_validate({"arguments": {"x-queue-type": "quorum", "unknown-setting": 1, **limits}})
    with _client(version, strict) as (client, calls):
        client.queues.create("limited", request)

    assert [call.method for call in calls] == ["GET", "PUT"]
    assert calls[1].url.raw_path == b"/api/queues/%2F/limited"
    arguments: dict[str, object] = {key: value for key, value in limits.items() if value is not None}
    arguments["x-queue-type"] = "quorum"
    if strict:
        arguments.update({"x-delivery-limit": 20, "x-overflow": "drop-head"})
    assert json.loads(calls[-1].content) == {"durable": True, "auto_delete": False, "arguments": arguments}


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
def test_invalid_quorum_limits_fail_before_a_write(strict: bool) -> None:
    with _client("4.3.8", strict) as (client, calls), pytest.raises(ValidationError):
        client.queues.create(
            "limited",
            QueueRequest.model_validate(
                {
                    "arguments": {
                        "x-queue-type": "quorum",
                        "x-max-length-bytes": False,
                        "x-message-ttl": -1,
                        "x-expires": 0,
                    }
                }
            ),
        )

    assert [call.method for call in calls] == ["GET"]


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize("offset", [None, 0, 42, 2**62 - 1])
@pytest.mark.parametrize(
    ("reported_version", "override"),
    [("4.4.2", None), ("4.3.9", RabbitMQVersion.parse("4.4.0"))],
    ids=["discovered", "override-at-minimum"],
)
def test_stream_initial_offset_exact_put_payload(
    strict: bool, offset: int | None, reported_version: str, override: RabbitMQVersion | None
) -> None:
    request = QueueRequest(arguments=StreamQueueRequest(initial_offset=offset))
    arguments: dict[str, object] = {"x-queue-type": "stream"}
    if offset is not None:
        arguments["x-stream-initial-offset"] = offset

    with _client(reported_version, strict, version_override=override) as (client, calls):
        client.queues.create("offset", request)

    assert [call.method for call in calls] == (["GET", "PUT"] if override is None else ["PUT"])
    assert calls[-1].url.raw_path == b"/api/queues/%2F/offset"
    assert json.loads(calls[-1].content) == {"durable": True, "auto_delete": False, "arguments": arguments}


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize(
    ("version", "override"),
    [("4.2.9", None), ("4.3.9", None), ("4.3.9", RabbitMQVersion.parse("4.3.9"))],
    ids=["4.2-discovered", "4.3-discovered", "4.3-override"],
)
def test_stream_initial_offset_rejects_known_older_versions(
    strict: bool, version: str, override: RabbitMQVersion | None
) -> None:
    request = QueueRequest(arguments=StreamQueueRequest(initial_offset=0))
    with _client("4.4.2" if override else version, strict, version_override=override) as (client, calls):
        with pytest.raises(UnsupportedBrokerFeatureError) as raised:
            client.queues.create("offset", request)
        assert raised.value.feature == "x-stream-initial-offset"
        assert raised.value.broker_version == version
        assert raised.value.minimum_version == "4.4.0"
        assert [(call.method, call.url.path) for call in calls] == (
            [("GET", "/api/overview")] if override is None else []
        )

        client.queues.create("offset", QueueRequest(arguments=StreamQueueRequest()))
        assert json.loads(calls[-1].content)["arguments"] == {"x-queue-type": "stream"}


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
def test_invalid_stream_initial_offset_fails_before_put(strict: bool) -> None:
    wire = {"arguments": {"x-queue-type": "stream", "x-stream-initial-offset": True}}
    with _client("4.4.2", strict) as (client, calls), pytest.raises(ValidationError):
        client.queues.create("offset", QueueRequest.model_validate(wire))
    assert [call.method for call in calls] == ["GET"]


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize("version", [None, RabbitMQVersion.parse("4.4.2")], ids=["unversioned", "known-4.4"])
def test_direct_stream_write_preserves_broker_feature_flag_refusal(
    strict: bool, version: RabbitMQVersion | None
) -> None:
    calls: list[httpx2.Request] = []
    reason = "Feature flag 'rabbitmq_4.4.0' is required to declare a stream with x-stream-initial-offset"

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(400, json={"error": "bad_request", "reason": reason})

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        manager = QueueManager(adapter, "%2F", strict, broker_version=version)
        with pytest.raises(BadRequestError) as raised:
            manager.create("offset", QueueRequest(arguments=StreamQueueRequest(initial_offset=42)))

    assert isinstance(raised.value, RabbitMQError)
    assert raised.value.status_code == 400
    assert raised.value.reason == reason
    (call,) = calls
    assert (call.method, call.url.raw_path) == ("PUT", b"/api/queues/%2F/offset")
    assert json.loads(call.content) == {
        "durable": True,
        "auto_delete": False,
        "arguments": {"x-queue-type": "stream", "x-stream-initial-offset": 42},
    }


def _write_policy(client: RabbitMQClient, definition: PolicyDefinition, *, operator: bool) -> None:
    if operator:
        client.operator_policies.create(
            "versioned",
            OperatorPolicyRequest(
                pattern="^work$",
                definition=definition,
                priority=1,
                apply_to=OperatorPolicyApplyTo.QUORUM_QUEUES,
            ),
        )
    else:
        client.policies.create(
            "versioned",
            PolicyRequest(pattern="^work$", definition=definition, priority=1, apply_to=PolicyApplyTo.QUORUM_QUEUES),
        )


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize("operator", [False, True], ids=["regular", "operator"])
@pytest.mark.parametrize(
    ("feature", "value"),
    [
        ("delayed-retry-type", "disabled"),
        ("delayed-retry-min", 1_000),
        ("delayed-retry-max", 30_000),
        ("consumer-disconnected-timeout", 0),
        ("consumer-timeout", 120_000),
    ],
)
def test_versioned_policy_definitions(
    strict: bool, operator: bool, feature: str, value: str | int, supported_broker: tuple[str, RabbitMQVersion | None]
) -> None:
    definition = PolicyDefinition.model_validate({feature: value})

    if feature != "consumer-timeout":
        with _client("4.2.9", strict) as (client, calls):
            with pytest.raises(UnsupportedBrokerFeatureError) as raised:
                _write_policy(client, definition, operator=operator)
            _assert_blocked(raised.value, feature)
            assert [call.method for call in calls] == ["GET"]

    version, override = supported_broker
    with _client(version, strict, version_override=override) as (client, calls):
        _write_policy(client, definition, operator=operator)
        assert [call.method for call in calls] == (["GET", "PUT"] if override is None else ["PUT"])
        endpoint = "operator-policies" if operator else "policies"
        assert calls[-1].url.raw_path == f"/api/{endpoint}/%2F/versioned".encode()
        assert json.loads(calls[-1].content) == {
            "pattern": "^work$",
            "definition": {feature: value},
            "priority": 1,
            "apply-to": "quorum_queues",
        }


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize(
    ("source", "expected_endpoint"),
    [
        (
            Amqp091ShovelSource(src_queue="source", src_consumer_name="archive-reader"),
            {"src-protocol": "amqp091", "src-queue": "source", "src-predeclared": False},
        ),
        (
            Amqp10ShovelSource(src_address="/queues/source", src_consumer_name="archive-reader"),
            {"src-protocol": "amqp10", "src-address": "/queues/source"},
        ),
        (
            LocalShovelSource(src_queue="source", src_consumer_name="archive-reader"),
            {"src-protocol": "local", "src-queue": "source", "src-predeclared": False},
        ),
    ],
    ids=["amqp091", "amqp10", "local"],
)
def test_versioned_shovel_consumer_name(
    strict: bool,
    source: Amqp091ShovelSource | Amqp10ShovelSource | LocalShovelSource,
    expected_endpoint: dict[str, object],
    supported_broker: tuple[str, RabbitMQVersion | None],
) -> None:
    request = ShovelRequest(
        src_uri="amqp://source",
        dest_uri="amqp://destination",
        src_arguments=source,
        dest_arguments=Amqp091ShovelDestination(dest_queue="archive"),
    )

    with _client("4.2.9", strict) as (client, calls):
        with pytest.raises(UnsupportedBrokerFeatureError) as raised:
            client.shovels.create("versioned", request)
        _assert_blocked(raised.value, "src-consumer-name")
        assert [call.method for call in calls] == ["GET"]

    version, override = supported_broker
    with _client(version, strict, version_override=override) as (client, calls):
        client.shovels.create("versioned", request)
        assert [call.method for call in calls] == (["GET", "PUT"] if override is None else ["PUT"])
        assert calls[-1].url.raw_path == b"/api/parameters/shovel/%2F/versioned"
        assert json.loads(calls[-1].content) == {
            "value": {
                "src-uri": "amqp://source",
                "dest-uri": "amqp://destination",
                "ack-mode": "on-confirm",
                "src-delete-after": "never",
                "reconnect-delay": 1,
                "src-prefetch-count": 1000,
                "src-consumer-name": "archive-reader",
                "dest-protocol": "amqp091",
                "dest-queue": "archive",
                "dest-predeclared": False,
                "dest-add-forward-headers": False,
                "dest-add-timestamp-header": False,
                **expected_endpoint,
            }
        }


@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
def test_42_preserves_legacy_timeout_fields_and_custom_policy_keys(strict: bool) -> None:
    wire_definition = {"consumer-timeout": 60_000, "plugin-setting": {"enabled": True}}
    definition = PolicyDefinition.model_validate(wire_definition)

    with _client("4.2.9", strict) as (client, calls):
        client.queues.create("versioned", QueueRequest(arguments=QuorumQueueRequest(consumer_timeout=60_000)))
        _write_policy(client, definition, operator=False)
        _write_policy(client, definition, operator=True)

    assert [call.method for call in calls] == ["GET", "PUT", "PUT", "PUT"]
    assert json.loads(calls[1].content)["arguments"]["x-consumer-timeout"] == 60_000
    for call in calls[2:]:
        assert json.loads(call.content)["definition"] == wire_definition


def test_version_override_validates_without_discovering_the_broker() -> None:
    request = QueueRequest(arguments=QuorumQueueRequest(consumer_disconnected_timeout=0))

    with _client("4.3.8", strict=False, version_override=RabbitMQVersion.parse("4.2.9")) as (client, calls):
        with pytest.raises(UnsupportedBrokerFeatureError) as raised:
            client.queues.create("versioned", request)
        _assert_blocked(raised.value, "x-consumer-disconnected-timeout")
        assert not calls


def test_direct_manager_can_supply_a_broker_version() -> None:
    calls: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        return httpx2.Response(201)

    request = QueueRequest(arguments=QuorumQueueRequest(delayed_retry_min=1_000))
    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        versioned = QueueManager(adapter, "%2F", False, broker_version=RabbitMQVersion.parse("4.2.9"))
        with pytest.raises(UnsupportedBrokerFeatureError) as raised:
            versioned.create("versioned", request)
        _assert_blocked(raised.value, "x-delayed-retry-min")
        assert not calls

        QueueManager(adapter, "%2F", False).create("versioned", request)

    (call,) = calls
    assert call.method == "PUT"
    assert json.loads(call.content)["arguments"]["x-delayed-retry-min"] == 1_000
