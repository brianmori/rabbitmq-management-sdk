from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import httpx2

from rabbitmq_management_sdk.exceptions import (
    ConnectionError as RMQConnectionError,
)
from rabbitmq_management_sdk.exceptions import (
    TimeoutError as RMQTimeoutError,
)
from rabbitmq_management_sdk.exceptions import (
    TransportError,
    api_error_from_response,
)
from rabbitmq_management_sdk.http_adapter.base import HttpResponse
from rabbitmq_management_sdk.http_adapter.config import TimeoutConfig

if TYPE_CHECKING:
    import ssl
    from types import TracebackType


def _management_origin(host: str, port: int, *, tls: bool) -> httpx2.URL:
    """Build the origin from separate components so IPv6 literals are bracketed once."""
    try:
        return httpx2.URL(scheme="https" if tls else "http", host=host, port=port)
    except httpx2.InvalidURL as exc:
        raise TransportError("Invalid RabbitMQ management URL") from exc


class Httpx2Adapter:
    """HTTP adapter implementation using HTTPX2.

    Custom transports must use HTTPX2 types. Retries are provided by the factory.
    Use as a context manager or call .close() explicitly.
    """

    def __init__(
        self,
        host: str,
        *,
        port: int,
        timeout: TimeoutConfig | None = None,
        default_headers: dict[str, str] | None = None,
        ssl_context: ssl.SSLContext | None = None,
        max_redirects: int = 5,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:

        to = timeout or TimeoutConfig()
        self._client = httpx2.Client(
            base_url=_management_origin(host, port, tls=ssl_context is not None),
            timeout=httpx2.Timeout(
                connect=to.connect,
                read=to.read,
                write=to.write,
                pool=to.pool,
            ),
            headers=default_headers or {},
            verify=ssl_context or True,
            max_redirects=max_redirects,
            follow_redirects=True,
            transport=transport,
        )

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:

        if self._client.is_closed:
            raise TransportError("HTTP adapter is closed")
        try:
            request = self._client.build_request(
                method=method.upper(),
                url=path,
                params=params,
                json=json,
                headers=headers,
            )
            if request.method in {"GET", "HEAD", "OPTIONS", "TRACE", "QUERY"}:
                response = self._client.send(request)
            else:
                response = self._send_write(request)
            response.raise_for_status()
            return HttpResponse(
                status_code=response.status_code,
                headers=response.headers,
                body=response.content,
            )
        except httpx2.HTTPStatusError as e:
            raise api_error_from_response(
                status_code=e.response.status_code,
                method=method.upper(),
                path=path,
                body=e.response.content,
            ) from e
        except httpx2.TimeoutException as e:
            raise RMQTimeoutError(f"Request timed out: {method.upper()} {path}") from e
        except httpx2.NetworkError as e:
            raise RMQConnectionError(f"Network error: {method.upper()} {path}") from e
        except httpx2.InvalidURL as e:
            raise TransportError("Invalid HTTP request URL") from e
        except httpx2.HTTPError as e:
            raise TransportError(f"HTTP error: {method.upper()} {path}") from e

    def _send_write(self, request: httpx2.Request) -> httpx2.Response:
        delete_params = request.url.params if request.method == "DELETE" else None
        for _ in range(self._client.max_redirects + 1):
            # Use HTTPX2's resolved request to preserve URL encoding and header handling.
            response = self._client.send(request, follow_redirects=False, stream=True)
            try:
                if not response.is_redirect:
                    response.read()
                    return response

                next_request = response.next_request
                locations = response.headers.get_list("Location")
                if (
                    response.status_code not in {HTTPStatus.TEMPORARY_REDIRECT, HTTPStatus.PERMANENT_REDIRECT}
                    or next_request is None
                    or len(locations) != 1
                    or not locations[0].strip()
                    or next_request.url.origin != request.url.origin
                    or next_request.url.userinfo
                    or next_request.method != request.method
                    or next_request.read() != request.read()
                ):
                    raise TransportError(f"Unsafe HTTP {response.status_code} redirect for {request.method}")

                if delete_params:
                    next_params = next_request.url.params
                    if any(next_params.get_list(key) != delete_params.get_list(key) for key in delete_params):
                        raise TransportError(f"HTTP {response.status_code} redirect changes DELETE query parameters")

                response.read()
                request = next_request
            finally:
                response.close()

        raise httpx2.TooManyRedirects("Exceeded maximum allowed redirects.", request=request)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Httpx2Adapter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()
