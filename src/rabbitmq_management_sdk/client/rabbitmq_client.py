from __future__ import annotations

import logging
from contextlib import suppress
from http import HTTPMethod
from typing import TYPE_CHECKING

from rabbitmq_management_sdk.client.audit_capture import AuditCapture
from rabbitmq_management_sdk.client.config import RabbitMQMajorVersion, RabbitMQVersion
from rabbitmq_management_sdk.client.utils import create_ssl_context
from rabbitmq_management_sdk.exceptions import APIError, MalformedResponseError, RabbitMQError, TransportError
from rabbitmq_management_sdk.http_adapter import HttpAdapter, HttpResponse, factory
from rabbitmq_management_sdk.http_adapter.config import BasicAuthentication
from rabbitmq_management_sdk.resources.v4.admin.services import AdminManager
from rabbitmq_management_sdk.resources.v4.bindings.services import BindingManager
from rabbitmq_management_sdk.resources.v4.exchanges.services import ExchangeManager
from rabbitmq_management_sdk.resources.v4.policies.services import OperatorPolicyManager, PolicyManager
from rabbitmq_management_sdk.resources.v4.queues.services import QueueManager
from rabbitmq_management_sdk.resources.v4.shovels.services import ShovelManager

if TYPE_CHECKING:
    import ssl
    from types import TracebackType

    from rabbitmq_management_sdk.client.config import Config

logger = logging.getLogger(__name__)


class RabbitMQClient:
    """Client for the RabbitMQ Management API.

    Attributes:
      _config: Configuration for the client.
      _ha: HTTP adapter for making API requests.
      _basic_auth: Basic authentication for API requests.
      _version: Semantic version of the RabbitMQ server.

    Raises:
        TransportError: If the management URL is invalid or TLS certificate loading fails.
    """

    def __init__(self, config: Config) -> None:
        self._config = config
        self._closed = False
        self._ha: HttpAdapter
        self._basic_auth: BasicAuthentication
        self._overview_version: str | None = None
        self._overview_cluster_name: str | None = None

        default_headers: dict[str, str] = {}
        ssl_context: ssl.SSLContext | None = None

        if config.password is not None and config.username is not None:
            self._basic_auth = BasicAuthentication(
                username=config.username, password=config.password.get_secret_value()
            )
            default_headers["Authorization"] = self._basic_auth.auth_header

        if config.ssl_context:
            try:
                ssl_context = create_ssl_context(config.ssl_context)
            except OSError as exc:
                raise TransportError("Could not initialize TLS context") from exc

        self._ha = factory.create_adapter(
            host=config.host, port=config.port, default_headers=default_headers, ssl_context=ssl_context
        )

        try:
            self._version: RabbitMQVersion = self._get_version()
        except BaseException:
            with suppress(Exception):
                self.close()
            raise

        logger.debug(
            "RabbitMQClient initialized",
            extra={"host": config.host, "port": config.port, "version": self._version},
        )

    def _get_version(self) -> RabbitMQVersion:
        """Retrieves the RabbitMQ version from the server.

        Returns:
            RabbitMQVersion: The semantic version of the RabbitMQ server.

        Raises:
            RabbitMQError: If there is a problem communicating with the server or parsing the version.
        """
        if self._config.version_override is not None:
            return self._config.version_override

        overview_path = "/api/overview"
        operation = f"{HTTPMethod.GET} {overview_path}"
        try:
            hr: HttpResponse = self._ha.request(method=HTTPMethod.GET, path=overview_path)
            data = hr.json()
        except RabbitMQError as e:
            logger.error(
                "RabbitMQ version detection failed during %s. "
                "Consider setting version_override in Config and/or proxy settings.",
                operation,
                extra={
                    "operation": operation,
                    "status_code": e.status_code if isinstance(e, APIError) else None,
                    "exception_class": type(e).__name__,
                },
            )
            raise

        if not isinstance(data, dict):
            raise MalformedResponseError("Expected a JSON object from /api/overview")
        rabbitmq_version = data.get("rabbitmq_version")

        if not isinstance(rabbitmq_version, str):
            logger.error(
                "RabbitMQ version field missing or not a string in the %s response. "
                "Consider setting version_override in Config.",
                operation,
                extra={
                    "operation": operation,
                    "status_code": hr.status_code,
                    "version_type": type(rabbitmq_version).__name__,
                },
            )
            raise MalformedResponseError(
                f"Expected a string for rabbitmq_version, got {type(rabbitmq_version).__name__}. "
                "Set version_override in Config to bypass detection."
            )

        try:
            version = RabbitMQVersion.parse(rabbitmq_version)
        except ValueError as e:
            logger.error(
                "RabbitMQ version string in the %s response could not be parsed.",
                operation,
                extra={
                    "operation": operation,
                    "status_code": hr.status_code,
                    "exception_class": type(e).__name__,
                },
            )
            raise MalformedResponseError(
                "Could not parse rabbitmq_version. Set version_override in Config to bypass detection."
            ) from e
        self._overview_version = rabbitmq_version
        cluster_name = data.get("cluster_name")
        self._overview_cluster_name = cluster_name if isinstance(cluster_name, str) else None
        return version

    def close(self) -> None:
        """Release the owned HTTP adapter; repeated calls are harmless."""
        if not self._closed:
            self._ha.close()
            self._closed = True

    def __enter__(self) -> RabbitMQClient:
        if self._closed:
            raise TransportError("RabbitMQClient is closed")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def version(self) -> RabbitMQVersion:
        """The RabbitMQ server version detected at construction (or the configured override)."""
        return self._version

    def collect_audit_capture(self, *, page_size: int = 100, supplement_queue_policies: bool = False) -> AuditCapture:
        """Read cluster definitions and every accessible queue and exchange page.

        Requests use this client's configured Management API connection.
        Reads are sequential and their visibility depends on the account's
        permissions. The returned capture has been sanitized for offline audit.

        Args:
            page_size: Maximum number of resources per page, from 1 to 500.
            supplement_queue_policies: Fill missing queue policy fields from
                paginated vhost listings with statistics disabled. Records the
                additional reads and their contributions in a version 2 bundle.

        Raises:
            AuditCaptureError: If a read fails, page evidence is inconsistent,
                or the two queue listings disagree on identities or policies.
        """
        return AuditCapture._collect(
            self.admin,
            self.queues,
            self.exchanges,
            page_size=page_size,
            supplement_queue_policies=supplement_queue_policies,
            overview_version=self._overview_version,
            overview_cluster_name=self._overview_cluster_name,
        )

    @property
    def queues(self) -> QueueManager:
        if self._version.major == RabbitMQMajorVersion.V4:
            return QueueManager(
                http_client=self._ha,
                vhost=self._config.virtual_host_safe,
                strict=self._config.strict,
                broker_version=self._version,
            )
        raise NotImplementedError(f"Version {self._version} not supported")

    @property
    def admin(self) -> AdminManager:
        if self._version.major == RabbitMQMajorVersion.V4:
            return AdminManager(http_client=self._ha, strict=self._config.strict)
        raise NotImplementedError(f"Version {self._version} not supported")

    @property
    def exchanges(self) -> ExchangeManager:
        if self._version.major == RabbitMQMajorVersion.V4:
            return ExchangeManager(
                http_client=self._ha, vhost=self._config.virtual_host_safe, strict=self._config.strict
            )
        raise NotImplementedError(f"Version {self._version} not supported")

    @property
    def bindings(self) -> BindingManager:
        if self._version.major == RabbitMQMajorVersion.V4:
            return BindingManager(
                http_client=self._ha, vhost=self._config.virtual_host_safe, strict=self._config.strict
            )
        raise NotImplementedError(f"Version {self._version} not supported")

    @property
    def shovels(self) -> ShovelManager:
        if self._version.major == RabbitMQMajorVersion.V4:
            return ShovelManager(
                http_client=self._ha,
                vhost=self._config.virtual_host_safe,
                strict=self._config.strict,
                broker_version=self._version,
            )
        raise NotImplementedError(f"Version {self._version} not supported")

    @property
    def policies(self) -> PolicyManager:
        """Regular policies scoped to the configured virtual host."""
        if self._version.major == RabbitMQMajorVersion.V4:
            return PolicyManager(
                http_client=self._ha,
                vhost=self._config.virtual_host_safe,
                strict=self._config.strict,
                broker_version=self._version,
            )
        raise NotImplementedError(f"Version {self._version} not supported")

    @property
    def operator_policies(self) -> OperatorPolicyManager:
        """Operator policies scoped to the configured virtual host."""
        if self._version.major == RabbitMQMajorVersion.V4:
            return OperatorPolicyManager(
                http_client=self._ha,
                vhost=self._config.virtual_host_safe,
                strict=self._config.strict,
                broker_version=self._version,
            )
        raise NotImplementedError(f"Version {self._version} not supported")
