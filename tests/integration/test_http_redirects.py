"""HTTPX2 redirect behavior for management reads and writes."""

from __future__ import annotations

import httpx2
import pytest

from rabbitmq_management_sdk import (
    BindingRequest,
    ClassicQueueRequest,
    ConflictError,
    QueueDeleteOptions,
    QueueRequest,
    TransportError,
)
from rabbitmq_management_sdk.http_adapter.httpx2 import Httpx2Adapter
from rabbitmq_management_sdk.http_adapter.retry import RetryTransport
from rabbitmq_management_sdk.resources.v4.admin.services import AdminManager
from rabbitmq_management_sdk.resources.v4.bindings.services import BindingManager
from rabbitmq_management_sdk.resources.v4.queues.services import QueueManager

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("redirect_host", ["localhost", "other.example"])
def test_redirect_preserves_encoded_path_and_scopes_authorization(redirect_host: str) -> None:
    seen: list[httpx2.Request] = []
    path = "/api/queues/%2F/orders%2Feu%3F%25"
    authorization = "Basic fixture-token"

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx2.Response(302, headers={"Location": f"http://{redirect_host}:15672{path}"})
        return httpx2.Response(200, json={"name": "orders/eu?%"})

    with Httpx2Adapter(
        host="localhost",
        port=15672,
        default_headers={"Authorization": authorization},
        transport=httpx2.MockTransport(handler),
    ) as adapter:
        response = adapter.request(method="GET", path="/api/redirect")

    assert response.json() == {"name": "orders/eu?%"}
    assert len(seen) == 2
    assert seen[1].url.raw_path == path.encode("ascii")
    assert seen[0].headers["Authorization"] == authorization
    expected = authorization if redirect_host == "localhost" else None
    assert seen[1].headers.get("Authorization") == expected


@pytest.mark.parametrize(
    ("method", "status"),
    [(method, status) for method in ("PUT", "DELETE", "POST") for status in (302, 303)] + [("POST", 301)],
)
def test_write_rejects_redirect_before_sending_get(method: str, status: int) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if request.method == "GET" and request.url.path == "/landing":
            return httpx2.Response(200, html="<html>Signed in</html>")
        return httpx2.Response(status, headers={"Location": "/landing"})

    with (
        RetryTransport(Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler))) as adapter,
        pytest.raises(TransportError, match="redirect") as exc_info,
    ):
        queues = QueueManager(adapter, "%2F", False)
        if method == "PUT":
            queues.create("orders", QueueRequest(arguments=ClassicQueueRequest()))
        elif method == "DELETE":
            queues.delete("orders")
        else:
            AdminManager(adapter, False).enable_vhost_deletion_protection("/expiry")

    assert [request.method for request in seen] == [method]
    assert "/landing" not in str(exc_info.value)


@pytest.mark.parametrize("status", [307, 308])
def test_binding_redirect_preserves_post_body_and_encoded_path(status: int) -> None:
    seen: list[httpx2.Request] = []
    target = "/routed/api/bindings/%2F/e/source%2Feu/q/orders%3F%25"
    authorization = "Basic fixture-token"

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx2.Response(status, headers={"Location": target})
        return httpx2.Response(201, headers={"Location": f"{target}/order%2Fcreated"})

    with Httpx2Adapter(
        host="localhost",
        port=15672,
        default_headers={"Authorization": authorization},
        transport=httpx2.MockTransport(handler),
    ) as adapter:
        binding = BindingManager(adapter, "%2F", False).create_exchange_to_queue(
            "source/eu", "orders?%", BindingRequest(routing_key="order/created")
        )

    assert binding.properties_key == "order/created"
    original, redirected = seen
    assert original.method == redirected.method == "POST"
    assert original.content == redirected.content
    assert redirected.url.raw_path == target.encode("ascii")
    assert redirected.headers["Authorization"] == authorization


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("final_status", [204, 409])
def test_guarded_queue_delete_can_follow_redirect_with_both_conditions(status: int, final_status: int) -> None:
    seen: list[httpx2.Request] = []
    target = "/routed/api/queues/%2F/orders?if-unused=true&if-empty=true"

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx2.Response(status, headers={"Location": target})
        if final_status == 409:
            return httpx2.Response(409, json={"reason": "queue is not empty"})
        return httpx2.Response(final_status)

    with Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter:
        manager = QueueManager(adapter, "%2F", False)
        options = QueueDeleteOptions(if_empty=True, if_unused=True)
        if final_status == 409:
            with pytest.raises(ConflictError) as exc_info:
                manager.delete("orders", options=options)
            assert exc_info.value.reason == "queue is not empty"
        else:
            manager.delete("orders", options=options)

    assert [request.method for request in seen] == ["DELETE", "DELETE"]
    assert seen[1].url.raw_path == target.encode("ascii")


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize(
    "location",
    [
        pytest.param("/routed", id="missing-conditions"),
        pytest.param("/routed?if-empty=true&if-unused=false", id="changed-condition"),
        pytest.param("/routed?if-empty=true&if-empty=false&if-unused=true", id="duplicate-condition"),
        pytest.param("http://other.example:15672/routed?if-empty=true&if-unused=true", id="different-host"),
        pytest.param("http://localhost:15673/routed?if-empty=true&if-unused=true", id="different-port"),
        pytest.param("https://localhost:15672/routed?if-empty=true&if-unused=true", id="different-scheme"),
        pytest.param("http://user:secret@localhost:15672/routed?if-empty=true&if-unused=true", id="userinfo"),
    ],
)
def test_guarded_queue_delete_rejects_unsafe_redirect(status: int, location: str) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx2.Response(status, headers={"Location": location})
        return httpx2.Response(204)

    with (
        RetryTransport(Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler))) as adapter,
        pytest.raises(TransportError, match="redirect") as exc_info,
    ):
        QueueManager(adapter, "%2F", False).delete("orders", options=QueueDeleteOptions(if_empty=True, if_unused=True))

    assert [request.url.raw_path for request in seen] == [b"/api/queues/%2F/orders?if-empty=true&if-unused=true"]
    assert "/routed" not in str(exc_info.value)
    assert "secret" not in str(exc_info.value)


@pytest.mark.parametrize("locations", [[], [("Location", "")], [("Location", "/one"), ("Location", "/two")]])
def test_write_rejects_missing_or_ambiguous_redirect_location(locations: list[tuple[str, str]]) -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.method)
        return httpx2.Response(307, headers=locations) if len(seen) == 1 else httpx2.Response(204)

    with (
        Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler)) as adapter,
        pytest.raises(TransportError, match="redirect"),
    ):
        QueueManager(adapter, "%2F", False).delete("orders")

    assert seen == ["DELETE"]


@pytest.mark.parametrize("second_status", [302, 307])
def test_queue_put_checks_each_redirect_and_respects_limit(second_status: int) -> None:
    seen: list[tuple[str, bytes, bytes]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.method, request.url.raw_path, request.content))
        if len(seen) == 1:
            return httpx2.Response(307, headers={"Location": "/routed/api/queues/%2F/orders"})
        return httpx2.Response(second_status, headers={"Location": "/landing"})

    max_redirects = 1 if second_status == 307 else 5
    with (
        Httpx2Adapter(
            host="localhost", port=15672, max_redirects=max_redirects, transport=httpx2.MockTransport(handler)
        ) as adapter,
        pytest.raises(TransportError) as exc_info,
    ):
        QueueManager(adapter, "%2F", False).create("orders", QueueRequest(arguments=ClassicQueueRequest()))

    assert len(seen) == 2
    original, redirected = seen
    assert original[:2] == ("PUT", b"/api/queues/%2F/orders")
    assert redirected == ("PUT", b"/routed/api/queues/%2F/orders", original[2])
    if second_status == 307:
        assert isinstance(exc_info.value.__cause__, httpx2.TooManyRedirects)
