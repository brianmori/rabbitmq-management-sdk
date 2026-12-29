"""Client initialization, authentication headers, and owned-adapter lifetime."""

from __future__ import annotations

import base64
import json
import ssl
from unittest.mock import patch

import httpx2
import pytest

from rabbitmq_management_sdk import (
    Config,
    MalformedResponseError,
    RabbitMQClient,
    RabbitMQVersion,
    TransportError,
    UnauthorizedError,
)
from rabbitmq_management_sdk.exceptions import ConnectionError
from rabbitmq_management_sdk.http_adapter.base import HttpResponse
from rabbitmq_management_sdk.http_adapter.config import BasicAuthentication
from rabbitmq_management_sdk.http_adapter.httpx2 import Httpx2Adapter

pytestmark = pytest.mark.unit
_CLIENT_LOGGER = "rabbitmq_management_sdk.client.rabbitmq_client"


class _Adapter:
    def __init__(self, body: bytes = b'{"rabbitmq_version":"4.3.4"}') -> None:
        self.body = body
        self.requests = 0
        self.closes = 0
        self.request_error: Exception | None = None
        self.close_error: Exception | None = None

    def request(self, *, method: str, path: str) -> HttpResponse:
        self.requests += 1
        if self.request_error is not None:
            raise self.request_error
        return HttpResponse(200, {}, self.body)

    def close(self) -> None:
        self.closes += 1
        if self.close_error is not None:
            raise self.close_error


def _config(**overrides: object) -> Config:
    return Config.model_validate({"host": "localhost", "username": "user", "password": "password"} | overrides)


@pytest.mark.parametrize(
    ("host", "authority"),
    [
        ("::1", "[::1]"),
        ("[::1]", "[::1]"),
        ("2001:db8::10", "[2001:db8::10]"),
        ("::ffff:192.0.2.1", "[::ffff:192.0.2.1]"),
        ("192.0.2.1", "192.0.2.1"),
        ("broker.example", "broker.example"),
    ],
)
@pytest.mark.parametrize("tls", [False, True], ids=["http", "https"])
def test_management_url_matches_adapter_request(host: str, authority: str, tls: bool) -> None:
    config = _config(host=host, port=15671, ssl_context={} if tls else None)
    expected = f"{'https' if tls else 'http'}://{authority}:15671/api"
    assert config.base_url == expected
    assert config.host == host

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == f"{expected}/overview"
        assert request.headers["Host"] == f"{authority}:15671"
        return httpx2.Response(200, json={"rabbitmq_version": "4.3.4"})

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT) if tls else None
    with Httpx2Adapter(host, port=config.port, ssl_context=context, transport=httpx2.MockTransport(handler)) as adapter:
        adapter.request("GET", "/api/overview")


def test_invalid_management_host_raises_sdk_error_before_version_discovery() -> None:
    config = _config(host="2001:db8::invalid", version_override=RabbitMQVersion.parse("4.4.2"))
    with pytest.raises(TransportError) as caught:
        RabbitMQClient(config)
    assert isinstance(caught.value.__cause__, httpx2.InvalidURL)
    assert config.host not in str(caught.value)


def test_context_manager_closes_adapter_once() -> None:
    adapter = _Adapter()
    with patch("rabbitmq_management_sdk.client.rabbitmq_client.factory.create_adapter", return_value=adapter):
        with RabbitMQClient(_config()) as client:
            assert str(client.version) == "4.3.4"
            assert adapter.closes == 0
        client.close()

    assert adapter.requests == 1
    assert adapter.closes == 1
    with pytest.raises(TransportError, match="closed"), client:
        pytest.fail("a closed client must not be entered")


def test_context_manager_preserves_body_exception_and_closes() -> None:
    adapter = _Adapter()
    with (
        patch("rabbitmq_management_sdk.client.rabbitmq_client.factory.create_adapter", return_value=adapter),
        pytest.raises(ValueError, match="application failure"),
        RabbitMQClient(_config()),
    ):
        raise ValueError("application failure")
    assert adapter.closes == 1


@pytest.mark.parametrize(
    "body",
    [b"null", b"[]", b'"version"', b"true", b"42", b"{}", b'{"rabbitmq_version":4}', b'{"rabbitmq_version":"invalid"}'],
)
def test_invalid_overview_raises_sdk_error_and_closes(body: bytes) -> None:
    adapter = _Adapter(body)
    with (
        patch("rabbitmq_management_sdk.client.rabbitmq_client.factory.create_adapter", return_value=adapter),
        pytest.raises(MalformedResponseError),
    ):
        RabbitMQClient(_config())
    assert adapter.closes == 1


def test_failed_discovery_preserves_error_when_cleanup_also_fails() -> None:
    adapter = _Adapter()
    original = ConnectionError("broker unavailable")
    adapter.request_error = original
    adapter.close_error = RuntimeError("cleanup failure")
    with (
        patch("rabbitmq_management_sdk.client.rabbitmq_client.factory.create_adapter", return_value=adapter),
        pytest.raises(ConnectionError) as error,
    ):
        RabbitMQClient(_config())
    assert error.value is original
    assert adapter.closes == 1


def test_overview_http_error_logs_safe_fields_and_preserves_error_details(caplog: pytest.LogCaptureFixture) -> None:
    marker = "synthetic-overview-reason"
    payload = {"error": "not_authorised", "reason": marker}

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert (request.method, request.url.path) == ("GET", "/api/overview")
        return httpx2.Response(401, json=payload)

    adapter = Httpx2Adapter(host="localhost", port=15672, transport=httpx2.MockTransport(handler))
    with (
        patch(f"{_CLIENT_LOGGER}.factory.create_adapter", return_value=adapter),
        patch.object(adapter, "close", wraps=adapter.close) as close,
        pytest.raises(UnauthorizedError) as caught,
    ):
        RabbitMQClient(_config())

    close.assert_called_once_with()
    assert caught.value.status_code == 401
    assert caught.value.method == "GET"
    assert caught.value.path == "/api/overview"
    assert caught.value.reason == marker
    assert caught.value.error == payload["error"]
    assert caught.value.response_body is not None
    assert json.loads(caught.value.response_body) == payload
    assert isinstance(caught.value.__cause__, httpx2.HTTPStatusError)

    (record,) = [entry for entry in caplog.records if entry.name == _CLIENT_LOGGER]
    fields = vars(record)
    assert "GET /api/overview" in caplog.text
    assert marker not in caplog.text
    assert not any(marker in repr(value) for value in fields.values())
    assert record.exc_info is None
    assert fields["operation"] == "GET /api/overview"
    assert fields["status_code"] == 401
    assert fields["exception_class"] == "UnauthorizedError"


@pytest.mark.parametrize("case", ["missing", "non-string", "malformed"])
def test_invalid_overview_version_logs_without_raw_value(case: str, caplog: pytest.LogCaptureFixture) -> None:
    marker = "synthetic-overview-version"
    payload = {
        "missing": {"cluster_name": marker},
        "non-string": {"rabbitmq_version": {"detail": marker}},
        "malformed": {"rabbitmq_version": marker},
    }[case]
    adapter = _Adapter(json.dumps(payload).encode())

    with (
        patch(f"{_CLIENT_LOGGER}.factory.create_adapter", return_value=adapter),
        pytest.raises(MalformedResponseError) as caught,
    ):
        RabbitMQClient(_config())

    assert adapter.closes == 1
    (record,) = [entry for entry in caplog.records if entry.name == _CLIENT_LOGGER]
    fields = vars(record)
    assert "GET /api/overview" in caplog.text
    assert marker not in caplog.text
    assert not any(marker in repr(value) for value in fields.values())
    assert record.exc_info is None
    assert fields["operation"] == "GET /api/overview"
    assert fields["status_code"] == 200
    assert marker not in str(caught.value)
    if case == "malformed":
        assert isinstance(caught.value.__cause__, ValueError)
        assert marker in str(caught.value.__cause__)


def test_version_override_does_not_request_overview() -> None:
    adapter = _Adapter(b"null")
    with (
        patch("rabbitmq_management_sdk.client.rabbitmq_client.factory.create_adapter", return_value=adapter),
        RabbitMQClient(_config(version_override=RabbitMQVersion.parse("4.2.6"))) as client,
    ):
        assert str(client.version) == "4.2.6"
    assert adapter.requests == 0
    assert adapter.closes == 1


@pytest.mark.parametrize("username,password", [("usér", "päss秘密"), ("user", "")])
def test_basic_auth_sends_utf8_credentials_including_empty_password(username: str, password: str) -> None:
    adapter = _Adapter()
    with (
        patch("rabbitmq_management_sdk.client.rabbitmq_client.factory.create_adapter", return_value=adapter) as create,
        RabbitMQClient(_config(username=username, password=password)),
    ):
        authorization = create.call_args.kwargs["default_headers"]["Authorization"]
    scheme, token = authorization.split(" ", 1)
    assert scheme == "Basic"
    assert base64.b64decode(token).decode("utf-8") == f"{username}:{password}"


def test_basic_authentication_hides_password_in_default_text() -> None:
    marker = "synthetic-basic-password"
    credentials = BasicAuthentication(username="user", password=marker)

    assert marker not in str(credentials)
    assert marker not in repr(credentials)
    assert credentials.password == marker
    assert base64.b64decode(credentials.auth_header.removeprefix("Basic ")).decode("utf-8") == f"user:{marker}"


def test_cached_manager_raises_sdk_error_after_client_closes() -> None:
    adapter = Httpx2Adapter(
        host="localhost",
        port=15672,
        transport=httpx2.MockTransport(lambda request: httpx2.Response(200, json={"rabbitmq_version": "4.3.4"})),
    )
    with (
        patch("rabbitmq_management_sdk.client.rabbitmq_client.factory.create_adapter", return_value=adapter),
        RabbitMQClient(_config()) as client,
    ):
        queues = client.queues
    with pytest.raises(TransportError, match="closed"):
        queues.delete("queue")
