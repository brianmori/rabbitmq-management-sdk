from __future__ import annotations

from http import HTTPMethod
from typing import TYPE_CHECKING, Any

from rabbitmq_management_sdk._paths import quote_path_segment
from rabbitmq_management_sdk.resources._pagination import _iter_resource_pages
from rabbitmq_management_sdk.resources.base import Page, parse_one, parse_page
from rabbitmq_management_sdk.resources.v4._write_version import (
    _RABBITMQ_43,
    QUEUE_WRITE_VERSIONS,
    require_broker_feature,
    validate_write_version,
)
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse

if TYPE_CHECKING:
    from rabbitmq_management_sdk.client.config import RabbitMQVersion
    from rabbitmq_management_sdk.http_adapter import HttpAdapter
    from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_request import QueueDeleteOptions, QueueRequest


class QueueManager:
    def __init__(
        self, http_client: HttpAdapter, vhost: str, strict: bool, *, broker_version: RabbitMQVersion | None = None
    ) -> None:
        self._ha = http_client
        self._vhost = vhost
        self._strict = strict
        self._broker_version = broker_version

    def _for_vhost(self, vhost: str) -> QueueManager:
        """Reuse the same adapter and settings for a raw vhost from a cluster listing."""
        return QueueManager(self._ha, quote_path_segment(vhost), self._strict, broker_version=self._broker_version)

    def get(self, name: str, *, disable_stats: bool = False) -> QueueResponse:
        """Return one queue by name.

        Args:
            name: The name of the queue to retrieve.
            disable_stats: Exclude runtime statistics from the response.
        """
        return parse_one(
            self._ha.request(
                method=HTTPMethod.GET,
                path=f"/api/queues/{self._vhost}/{quote_path_segment(name)}",
                params=self._stats_params(disable_stats),
            ),
            QueueResponse,
        )

    def list_page_by_vhost(
        self,
        *,
        page: int = 1,
        page_size: int = 100,
        name: str | None = None,
        use_regex: bool = False,
        disable_stats: bool = False,
    ) -> Page[QueueResponse]:
        """Return one filtered page of queues in the configured virtual host.

        Args:
            page: One-based page number.
            page_size: Maximum number of queues returned per page.
            name: Optional queue name filter.
            use_regex: Treat ``name`` as a regular expression when true.
            disable_stats: Exclude runtime statistics from the response.
        """
        return self._list_page(
            path=f"/api/queues/{self._vhost}",
            page=page,
            page_size=page_size,
            name=name,
            use_regex=use_regex,
            disable_stats=disable_stats,
        )

    def list_by_vhost(
        self,
        *,
        page_size: int = 100,
        name: str | None = None,
        use_regex: bool = False,
        disable_stats: bool = False,
    ) -> list[QueueResponse]:
        """Return every queue in the configured virtual host.

        The manager fetches bounded pages until RabbitMQ reports that all matching
        queues have been returned. Use :meth:`list_page_by_vhost` when callers need
        one page and its pagination metadata.
        """
        return self._list_all_pages(
            path=f"/api/queues/{self._vhost}",
            page_size=page_size,
            name=name,
            use_regex=use_regex,
            disable_stats=disable_stats,
        )

    def list_page(
        self,
        *,
        page: int = 1,
        page_size: int = 100,
        name: str | None = None,
        use_regex: bool = False,
        disable_stats: bool = False,
    ) -> Page[QueueResponse]:
        """Return one filtered page of queues across all virtual hosts.

        Args:
            page: One-based page number.
            page_size: Maximum number of queues returned per page.
            name: Optional queue name filter.
            use_regex: Treat ``name`` as a regular expression when true.
            disable_stats: Exclude runtime statistics from the response.
        """
        return self._list_page(
            path="/api/queues",
            page=page,
            page_size=page_size,
            name=name,
            use_regex=use_regex,
            disable_stats=disable_stats,
        )

    def list_streams(self, *, page_size: int = 100, disable_stats: bool = False) -> list[QueueResponse]:
        """Return stream queues across all pages of the configured virtual host.

        Args:
            page_size: Maximum number of queues RabbitMQ returns per request.
            disable_stats: Exclude runtime statistics from the response.
        """
        return [
            queue
            for queue in self.list_by_vhost(page_size=page_size, disable_stats=disable_stats)
            if queue.type == "stream"
        ]

    def list_all(
        self,
        *,
        page_size: int = 100,
        name: str | None = None,
        use_regex: bool = False,
        disable_stats: bool = False,
    ) -> list[QueueResponse]:
        """Return every queue across all virtual hosts using bounded requests.

        Use :meth:`list_page` when callers need one page and its pagination metadata.
        """
        return self._list_all_pages(
            path="/api/queues",
            page_size=page_size,
            name=name,
            use_regex=use_regex,
            disable_stats=disable_stats,
        )

    def list_by_user(
        self,
        username: str,
        *,
        page_size: int = 100,
        name: str | None = None,
        use_regex: bool = False,
        disable_stats: bool = False,
    ) -> list[QueueResponse]:
        """Return every queue originally declared by a user across virtual hosts.

        Requires RabbitMQ 4.3.0 or later. Supply the raw username.
        """
        require_broker_feature("queues.list_by_user", self._broker_version, minimum=_RABBITMQ_43)
        return self._list_all_pages(
            path=f"/api/users/{quote_path_segment(username)}/queues",
            page_size=page_size,
            name=name,
            use_regex=use_regex,
            disable_stats=disable_stats,
        )

    def create(self, name: str, request: QueueRequest) -> None:
        payload = self._to_http_payload(request)
        arguments = payload["arguments"]
        validate_write_version(arguments, self._broker_version, QUEUE_WRITE_VERSIONS)
        queue_type = request.arguments.queue_type
        if queue_type in ("classic", "stream") and "x-consumer-timeout" in arguments:
            require_broker_feature(
                f"x-consumer-timeout on {queue_type} queues", self._broker_version, removed_in=_RABBITMQ_43
            )
        self._ha.request(
            method=HTTPMethod.PUT,
            path=f"/api/queues/{self._vhost}/{quote_path_segment(name)}",
            json=payload,
        )

    def delete(self, name: str, *, options: QueueDeleteOptions | None = None) -> None:
        """Delete a queue, subject to any conditions enabled in ``options``.

        Args:
            name: The raw queue name.
            options: Require an empty queue, no consumers, or both.

        Raises:
            APIError: If RabbitMQ refuses the deletion.
        """
        self._ha.request(
            method=HTTPMethod.DELETE,
            path=f"/api/queues/{self._vhost}/{quote_path_segment(name)}",
            params=options.to_query_params() if options is not None else None,
        )

    def _list_all_pages(
        self,
        *,
        path: str,
        page_size: int,
        name: str | None,
        use_regex: bool,
        disable_stats: bool,
    ) -> list[QueueResponse]:
        pages = _iter_resource_pages(
            lambda page: self._list_page(
                path=path,
                page=page,
                page_size=page_size,
                name=name,
                use_regex=use_regex,
                disable_stats=disable_stats,
            ),
            path=path,
            page_size=page_size,
        )
        return [item for page in pages for item in page.items]

    def _list_page(
        self,
        *,
        path: str,
        page: int,
        page_size: int,
        name: str | None,
        use_regex: bool,
        disable_stats: bool,
    ) -> Page[QueueResponse]:
        return parse_page(
            self._ha.request(
                method=HTTPMethod.GET,
                path=path,
                params=self._list_params(
                    page=page,
                    page_size=page_size,
                    name=name,
                    use_regex=use_regex,
                    disable_stats=disable_stats,
                ),
            ),
            QueueResponse,
        )

    @staticmethod
    def _stats_params(disable_stats: bool) -> dict[str, str] | None:
        return {"disable_stats": "true"} if disable_stats else None

    @staticmethod
    def _list_params(
        *,
        page: int,
        page_size: int,
        name: str | None,
        use_regex: bool,
        disable_stats: bool,
    ) -> dict[str, str]:
        params = {"page": str(page), "page_size": str(page_size)}
        if name is not None:
            params["name"] = name
            params["use_regex"] = str(use_regex).lower()
        if disable_stats:
            params["disable_stats"] = "true"
        return params

    def _to_http_payload(self, request: QueueRequest) -> dict[str, Any]:
        """Serialize a declaration while retaining its explicit queue type.

        Compatibility mode omits optional default arguments, but the queue type
        must stay inside ``arguments`` so the vhost default cannot override the
        requested implementation.

        Returns:
            A dictionary with keys "durable", "auto_delete",
            and "arguments" that can be sent as JSON in an HTTP request.
        """
        arguments = request.arguments.model_dump(
            by_alias=True,
            exclude_none=True,
            exclude_defaults=not self._strict,
        )
        arguments["x-queue-type"] = request.arguments.queue_type
        return {
            "durable": request.durable,
            "auto_delete": request.auto_delete,
            "arguments": arguments,
        }
