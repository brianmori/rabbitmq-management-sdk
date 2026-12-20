from __future__ import annotations

import json

import httpx2
import pytest

from rabbitmq_management_sdk import (
    BadRequestError,
    ClassicQueueRequest,
    DelayedRetryType,
    QueueDeleteOptions,
    QueueRequest,
    QuorumQueueRequest,
    RabbitMQVersion,
    StreamQueueRequest,
)
from rabbitmq_management_sdk.http_adapter.httpx2 import Httpx2Adapter
from rabbitmq_management_sdk.http_adapter.retry import RetryTransport
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QuorumQueueResponse, StreamQueueResponse
from rabbitmq_management_sdk.resources.v4.queues.services import QueueManager


@pytest.mark.integration
@pytest.mark.parametrize(
    "wire",
    [{}, {"x-member-placement-tag": None}, {"x-member-placement-tag": " AZ-é "}, {"x-member-placement-tag": [False]}],
    ids=["omitted", "explicit-null", "string", "legacy-echo"],
)
def test_queue_read_preserves_member_placement_tag_and_effective_policy(wire: dict[str, object]) -> None:
    arguments = {"x-queue-type": "quorum", **wire}
    effective = {"member-placement-tag": "rack", "member_placement_tag": {"literal": None}, "plugin-null": None}

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET" and request.url.raw_path == b"/api/queues/%2F/work?disable_stats=true"
        return httpx2.Response(
            200,
            json={
                "name": "work",
                "vhost": "/",
                "durable": True,
                "auto_delete": False,
                "type": "quorum",
                "node": "rabbit@node",
                "state": "running",
                "arguments": {**arguments, "member_placement_tag": "literal"},
                "effective_policy_definition": effective,
            },
        )

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        queue = QueueManager(adapter, "%2F", False).get("work", disable_stats=True)

    assert isinstance(queue.arguments, QuorumQueueResponse)
    assert queue.arguments.member_placement_tag == wire.get("x-member-placement-tag")
    assert queue.arguments.model_dump(by_alias=True, exclude_unset=True) == arguments
    assert queue.effective_policy_definition is not None
    assert queue.effective_policy_definition.member_placement_tag == "rack"
    assert queue.effective_policy_definition.model_dump() == effective


@pytest.mark.integration
@pytest.mark.parametrize("disable_stats", [False, True], ids=["stats", "no-stats"])
def test_stream_initial_offset_in_get_and_paginated_lists(disable_stats: bool) -> None:
    arguments = {"x-queue-type": "stream", "x-stream-initial-offset": 0}
    row = {
        "name": "offset",
        "vhost": "/",
        "durable": True,
        "auto_delete": False,
        "type": "stream",
        "node": "rabbit@node",
        "state": "running",
        "arguments": arguments,
        **({} if disable_stats else {"messages": 0}),
    }
    paths: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        path = request.url.raw_path.partition(b"?")[0]
        paths.append(path)
        params = {"disable_stats": "true"} if disable_stats else {}
        if path == b"/api/queues/%2F/offset":
            assert dict(request.url.params) == params
            return httpx2.Response(200, json=row)
        assert dict(request.url.params) == {**params, "page": "1", "page_size": "1"}
        return httpx2.Response(
            200,
            json={
                "page": 1,
                "page_size": 1,
                "page_count": 1,
                "item_count": 1,
                "total_count": 1,
                "filtered_count": 1,
                "items": [row],
            },
        )

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        manager = QueueManager(adapter, "%2F", False)
        (vhost_queue,) = manager.list_by_vhost(page_size=1, disable_stats=disable_stats)
        (cluster_queue,) = manager.list_all(page_size=1, disable_stats=disable_stats)
        (stream,) = manager.list_streams(page_size=1, disable_stats=disable_stats)
        found = manager.get("offset", disable_stats=disable_stats)

    assert paths == [b"/api/queues/%2F", b"/api/queues", b"/api/queues/%2F", b"/api/queues/%2F/offset"]
    assert found == vhost_queue == cluster_queue == stream
    assert found.messages == (None if disable_stats else 0)
    assert isinstance(found.arguments, StreamQueueResponse)
    assert found.arguments.initial_offset == 0
    assert found.arguments.model_dump(by_alias=True, exclude_unset=True) == arguments


@pytest.mark.integration
@pytest.mark.parametrize("version", ["4.3.9", "4.4.2"])
def test_user_queue_listing_encodes_username_and_reads_every_page(version: str) -> None:
    calls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        assert request.url.raw_path.partition(b"?")[0] == b"/api/users/owner%2Feu%3F%23%25%20caf%C3%A9/queues"
        page = request.url.params["page"]
        calls.append(page)
        assert dict(request.url.params) == {
            "page": page,
            "page_size": "1",
            "name": "^orders$",
            "use_regex": "true",
            "disable_stats": "true",
        }
        return httpx2.Response(
            200,
            json={
                "page": int(page),
                "page_size": 1,
                "page_count": 2,
                "item_count": 1,
                "total_count": 3,
                "filtered_count": 2,
                "items": [
                    {
                        "name": "orders",
                        "vhost": "a" if page == "1" else "b",
                        "durable": True,
                        "auto_delete": False,
                        "type": "quorum",
                        "node": "rabbit@node",
                        "state": "running",
                        "arguments": {"x-queue-type": "quorum"},
                    }
                ],
            },
        )

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        manager = QueueManager(adapter, "%2F", False, broker_version=RabbitMQVersion.parse(version))
        queues = manager.list_by_user(
            "owner/eu?#% café", page_size=1, name="^orders$", use_regex=True, disable_stats=True
        )

    assert calls == ["1", "2"]
    assert [(queue.vhost, queue.name) for queue in queues] == [("a", "orders"), ("b", "orders")]


@pytest.mark.integration
@pytest.mark.parametrize("stats_captured", [True, False])
def test_quorum_metrics_are_optional_and_preserve_captured_zeros(stats_captured: bool) -> None:
    stats = {
        "messages_by_priority": {"0": 1, "31": 2},
        "messages_active_priorities": 2,
        "messages_delayed": 0,
        "delayed_retry": "disabled",
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        return httpx2.Response(
            200,
            json={
                "name": "orders",
                "vhost": "/",
                "durable": True,
                "auto_delete": False,
                "type": "quorum",
                "node": "rabbit@node",
                "state": "running",
                "arguments": {"x-queue-type": "quorum"},
                **(stats if stats_captured else {}),
            },
        )

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        queue = QueueManager(adapter, "%2F", False).get("orders")

    assert queue.messages_by_priority == ({0: 1, 31: 2} if stats_captured else None)
    assert queue.messages_active_priorities == (2 if stats_captured else None)
    assert queue.messages_delayed == (0 if stats_captured else None)
    assert queue.delayed_retry == ("disabled" if stats_captured else None)
    assert queue.next_delayed_at is None
    assert queue.last_delayed_at is None


@pytest.mark.integration
@pytest.mark.parametrize(
    ("kwargs", "query"),
    [
        pytest.param({}, b"", id="omitted"),
        pytest.param({"options": QueueDeleteOptions()}, b"", id="neither"),
        pytest.param({"options": QueueDeleteOptions(if_empty=True)}, b"?if-empty=true", id="if-empty"),
        pytest.param({"options": QueueDeleteOptions(if_unused=True)}, b"?if-unused=true", id="if-unused"),
        pytest.param(
            {"options": QueueDeleteOptions(if_empty=True, if_unused=True)},
            b"?if-empty=true&if-unused=true",
            id="both",
        ),
    ],
)
def test_queue_delete_sends_conditions_on_one_request(kwargs: dict[str, QueueDeleteOptions], query: bytes) -> None:
    sent: list[tuple[str, bytes, bytes]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.method, request.url.raw_path, request.content))
        return httpx2.Response(204)

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        QueueManager(adapter, "%2F", False).delete("orders/eu?#% café", **kwargs)

    assert sent == [("DELETE", b"/api/queues/%2F/orders%2Feu%3F%23%25%20caf%C3%A9" + query, b"")]


@pytest.mark.integration
def test_queue_delete_propagates_broker_refusal_without_retrying() -> None:
    sent: list[tuple[str, bytes]] = []
    reason = "406 PRECONDITION_FAILED - queue 'orders' in vhost '/' not empty"

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append((request.method, request.url.raw_path))
        return httpx2.Response(400, json={"error": "bad_request", "reason": reason})

    with (
        RetryTransport(Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler))) as adapter,
        pytest.raises(BadRequestError) as exc,
    ):
        QueueManager(adapter, "%2F", False).delete("orders", options=QueueDeleteOptions(if_empty=True))

    assert exc.value.status_code == 400
    assert exc.value.reason == reason
    assert sent == [("DELETE", b"/api/queues/%2F/orders?if-empty=true")]


@pytest.mark.integration
@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize(
    "arguments",
    [ClassicQueueRequest(), QuorumQueueRequest(), StreamQueueRequest()],
    ids=["classic", "quorum", "stream"],
)
def test_queue_declaration_sends_explicit_type_in_arguments(
    strict: bool, arguments: ClassicQueueRequest | QuorumQueueRequest | StreamQueueRequest
) -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        assert request.url.raw_path == b"/api/queues/%2F/typed-queue"
        sent.append(json.loads(request.content))
        return httpx2.Response(201)

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        manager = QueueManager(adapter, "%2F", strict)
        manager.create("typed-queue", QueueRequest(arguments=arguments))

    assert len(sent) == 1
    (payload,) = sent
    assert "x-queue-type" not in payload
    assert payload["durable"] is True
    assert payload["auto_delete"] is False
    wire_arguments = payload["arguments"]
    assert isinstance(wire_arguments, dict)
    assert wire_arguments["x-queue-type"] == arguments.queue_type
    if arguments.queue_type in {"classic", "quorum"}:
        assert ("x-overflow" in wire_arguments) is strict
    if arguments.queue_type == "quorum":
        assert ("x-delivery-limit" in wire_arguments) is strict
        assert payload == {
            "durable": True,
            "auto_delete": False,
            "arguments": {"x-queue-type": "quorum", "x-delivery-limit": 20, "x-overflow": "drop-head"}
            if strict
            else {"x-queue-type": "quorum"},
        }


@pytest.mark.integration
@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize("retry_type", list(DelayedRetryType))
def test_queue_manager_sends_quorum_retry_and_timeout_configuration(strict: bool, retry_type: DelayedRetryType) -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        assert request.url.raw_path == b"/api/queues/%2F/retry"
        sent.append(json.loads(request.content))
        return httpx2.Response(201)

    arguments = QuorumQueueRequest(
        delayed_retry_type=retry_type,
        delayed_retry_min=1000,
        delayed_retry_max=30_000,
        consumer_timeout=0,
        consumer_disconnected_timeout=0,
    )
    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        QueueManager(adapter, "%2F", strict).create("retry", QueueRequest(arguments=arguments))

    expected: dict[str, object] = {
        "x-queue-type": "quorum",
        "x-delayed-retry-type": retry_type.value,
        "x-delayed-retry-min": 1000,
        "x-delayed-retry-max": 30_000,
        "x-consumer-timeout": 0,
        "x-consumer-disconnected-timeout": 0,
    }
    if strict:
        expected.update({"x-delivery-limit": 20, "x-overflow": "drop-head"})
    assert sent == [{"durable": True, "auto_delete": False, "arguments": expected}]


@pytest.mark.integration
@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize(
    ("arguments", "wire_key", "wire_value"),
    [
        (ClassicQueueRequest(message_ttl=60_000), "x-message-ttl", 60_000),
        (QuorumQueueRequest(delivery_limit=5), "x-delivery-limit", 5),
        (StreamQueueRequest(max_age="7D"), "x-max-age", "7D"),
    ],
    ids=["classic", "quorum", "stream"],
)
def test_queue_declaration_preserves_nondefault_arguments(
    strict: bool,
    arguments: ClassicQueueRequest | QuorumQueueRequest | StreamQueueRequest,
    wire_key: str,
    wire_value: str | int,
) -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(201)

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        QueueManager(adapter, "%2F", strict).create("configured-queue", QueueRequest(arguments=arguments))

    (payload,) = sent
    wire_arguments = payload["arguments"]
    assert isinstance(wire_arguments, dict)
    assert wire_arguments["x-queue-type"] == arguments.queue_type
    assert wire_arguments[wire_key] == wire_value


@pytest.mark.integration
@pytest.mark.parametrize("strict", [False, True], ids=["compatibility", "strict"])
@pytest.mark.parametrize(
    ("arguments", "wire_key", "other_queue_type_key"),
    [
        (QuorumQueueRequest(initial_cluster_size=5), "x-quorum-initial-group-size", "x-initial-cluster-size"),
        (StreamQueueRequest(initial_cluster_size=5), "x-initial-cluster-size", "x-quorum-initial-group-size"),
    ],
    ids=["quorum", "stream"],
)
def test_queue_declaration_sends_type_specific_initial_replication_size(
    strict: bool,
    arguments: QuorumQueueRequest | StreamQueueRequest,
    wire_key: str,
    other_queue_type_key: str,
) -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        sent.append(json.loads(request.content))
        return httpx2.Response(201)

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        QueueManager(adapter, "%2F", strict).create("replicated-queue", QueueRequest(arguments=arguments))

    (payload,) = sent
    wire_arguments = payload["arguments"]
    assert isinstance(wire_arguments, dict)
    assert wire_arguments["x-queue-type"] == arguments.queue_type
    assert wire_arguments[wire_key] == 5
    assert other_queue_type_key not in wire_arguments


@pytest.mark.integration
@pytest.mark.parametrize(
    ("queue_type", "wire_key"),
    [("quorum", "x-quorum-initial-group-size"), ("stream", "x-initial-cluster-size")],
)
def test_queue_response_parses_type_specific_initial_replication_size(queue_type: str, wire_key: str) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        return httpx2.Response(
            200,
            json={
                "name": "replicated-queue",
                "vhost": "/",
                "durable": True,
                "auto_delete": False,
                "exclusive": False,
                "type": queue_type,
                "node": "rabbit@node",
                "state": "running",
                "arguments": {"x-queue-type": queue_type, wire_key: 5},
            },
        )

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        queue = QueueManager(adapter, "%2F", False).get("replicated-queue")

    assert isinstance(queue.arguments, (QuorumQueueResponse, StreamQueueResponse))
    assert queue.arguments.queue_type == queue_type
    assert queue.arguments.initial_cluster_size == 5
    assert queue.arguments.model_dump(by_alias=True, exclude_none=True)[wire_key] == 5


@pytest.mark.integration
def test_list_streams_walks_all_vhost_pages_before_filtering() -> None:
    sent: list[str] = []
    queues = (("first", "stream"), ("classic", "classic"), ("quorum", "quorum"), ("last", "stream"))

    def handler(request: httpx2.Request) -> httpx2.Response:
        page = request.url.params["page"]
        sent.append(page)
        assert request.method == "GET"
        assert request.url.raw_path.partition(b"?")[0] == b"/api/queues/team%2Feu"
        assert dict(request.url.params) == {"page": page, "page_size": "1", "disable_stats": "true"}
        name, queue_type = queues[int(page) - 1]
        return httpx2.Response(
            200,
            json={
                "items": [
                    {
                        "name": name,
                        "vhost": "team/eu",
                        "type": queue_type,
                        "durable": True,
                        "auto_delete": False,
                        "node": "rabbit@node",
                        "state": "running",
                        "arguments": {"x-queue-type": queue_type},
                    }
                ],
                "page": int(page),
                "page_count": 4,
                "page_size": 1,
                "total_count": 4,
                "filtered_count": 4,
                "item_count": 1,
            },
        )

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        streams = QueueManager(adapter, "team%2Feu", False).list_streams(page_size=1, disable_stats=True)
    assert [stream.name for stream in streams] == ["first", "last"]
    assert sent == ["1", "2", "3", "4"]
