"""Collect and replay a sanitized RabbitMQ topology audit capture."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Final, Literal

from pydantic import AwareDatetime, ConfigDict, Field, StrictBool, field_validator, model_validator

from rabbitmq_management_sdk.client._capture_sanitization import CaptureSanitizer
from rabbitmq_management_sdk.client.cluster_auditor import ClusterAuditor
from rabbitmq_management_sdk.exceptions import (
    APIError,
    AuditCaptureError,
    MalformedResponseError,
    RabbitMQError,
    TopologyError,
)
from rabbitmq_management_sdk.resources._pagination import _iter_resource_pages, _page_metadata_issue
from rabbitmq_management_sdk.resources.base import RabbitMQBase
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse
from rabbitmq_management_sdk.topology.policy_routes import _policy_selection_captured
from rabbitmq_management_sdk.topology.queue_configuration import captured_broker_versions

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from rabbitmq_management_sdk.resources.base import Page
    from rabbitmq_management_sdk.resources.v4.admin.services import AdminManager
    from rabbitmq_management_sdk.resources.v4.exchanges.services import ExchangeManager
    from rabbitmq_management_sdk.resources.v4.queues.services import QueueManager
    from rabbitmq_management_sdk.topology.models import QuorumPlacementDefault

_MAX_PAGE_SIZE = 500
type _Endpoint = Literal["/api/definitions", "/api/queues", "/api/exchanges", "/api/queues/{vhost}"]
type _Resource = QueueResponse | ExchangeResponse
type _PolicyField = Literal["policy", "operator_policy", "effective_policy_definition"]
_POLICY_FIELDS: tuple[_PolicyField, ...] = ("policy", "operator_policy", "effective_policy_definition")
_VHOST_QUEUES: Final = "/api/queues/{vhost}"
_POLICY_READS_VERSION: Final = 2


class AuditCaptureRead(RabbitMQBase):
    """Path and UTC acquisition window for a Management API read."""

    model_config = ConfigDict(extra="forbid")

    path: _Endpoint
    started_at: AwareDatetime
    finished_at: AwareDatetime


class AuditCapturePage(RabbitMQBase):
    """Pagination counters reported on a single successful broker page."""

    model_config = ConfigDict(extra="forbid", strict=True)

    page: int
    page_count: int
    page_size: int
    total_count: int
    filtered_count: int
    item_count: int


class AuditCaptureListing(AuditCaptureRead):
    """Acquisition window and page evidence for an unfiltered listing."""

    requested_page_size: int
    pages: tuple[AuditCapturePage, ...]


class AuditCaptureQueuePolicyFields(RabbitMQBase):
    """Queue name and fields supplied by a supplemental vhost read."""

    model_config = ConfigDict(extra="forbid")

    name: str
    fields: tuple[_PolicyField, ...] = Field(min_length=1, max_length=3)


class AuditCaptureQueuePolicyRead(RabbitMQBase):
    """One vhost listing and its contributions to the cluster queue rows."""

    model_config = ConfigDict(extra="forbid")

    vhost: str
    disable_stats: StrictBool
    listing: AuditCaptureListing
    supplemented: tuple[AuditCaptureQueuePolicyFields, ...]


class AuditCaptureManifest(RabbitMQBase):
    """Provenance for one completed capture, without connection credentials."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1, 2]
    scope: Literal["cluster"]
    cluster_id: str | None
    cluster_name: str | None
    broker_version: str | None
    broker_version_source: Literal["definitions", "overview"] | None
    definitions: AuditCaptureRead
    queues: AuditCaptureListing
    exchanges: AuditCaptureListing
    queue_policy_reads: tuple[AuditCaptureQueuePolicyRead, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("schema_version", mode="before")
    @classmethod
    def _require_integer_schema_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("schema_version must be an integer")
        return value

    @model_validator(mode="after")
    def _check_policy_read_version(self) -> AuditCaptureManifest:
        if (self.schema_version == _POLICY_READS_VERSION) != (self.queue_policy_reads is not None):
            raise ValueError("Only version 2 captures require queue_policy_reads")
        return self


class _Bundle(RabbitMQBase):
    model_config = ConfigDict(extra="forbid")

    manifest: AuditCaptureManifest
    definitions: ClusterDefinitionsResponse
    queues: tuple[QueueResponse, ...]
    exchanges: tuple[ExchangeResponse, ...]


def _captured_cluster_ids(definitions: ClusterDefinitionsResponse) -> set[str]:
    """Return all distinct nonempty cluster IDs supplied by the definitions."""
    return {cluster_id for row in definitions.global_parameters if (cluster_id := row.as_internal_cluster_id())}


def _definitions_version(definitions: ClusterDefinitionsResponse) -> str | None:
    versions = captured_broker_versions(definitions)
    if len(versions) > 1:
        raise AuditCaptureError("Capture definitions contain conflicting broker versions")
    return versions[0] if versions else None


def _check_provenance(bundle: _Bundle) -> None:
    manifest = bundle.manifest
    ids = _captured_cluster_ids(bundle.definitions)
    if len(ids) > 1:
        raise AuditCaptureError("Capture definitions contain conflicting cluster IDs")
    if manifest.cluster_id and manifest.cluster_id not in ids:
        raise AuditCaptureError("Audit capture manifest and definitions disagree on the cluster ID")
    version = _definitions_version(bundle.definitions)
    match manifest.broker_version_source:
        case "definitions":
            # Schema 1 originally recorded even a branded product_version as
            # definitions provenance. Accept that claim for interoperability.
            recorded_version = version
            if manifest.schema_version == 1 and not recorded_version:
                recorded_version = bundle.definitions.product_version
            if not recorded_version or manifest.broker_version != recorded_version:
                raise AuditCaptureError("Audit capture manifest and definitions disagree on the broker version")
        case "overview":
            if not manifest.broker_version:
                raise AuditCaptureError("Audit capture manifest is missing the overview broker version")
            if version and manifest.broker_version != version:
                raise AuditCaptureError("Capture overview and definitions disagree on the broker version")
        case None:
            if manifest.broker_version is not None:
                raise AuditCaptureError("Audit capture manifest is missing the broker version source")
    if manifest.queue_policy_reads is not None:
        _check_read_windows(manifest)
        _check_queue_policy_reads(manifest.queue_policy_reads, bundle.queues, manifest.queues.requested_page_size)


def _check_read_windows(manifest: AuditCaptureManifest) -> None:
    """Require sequential version 2 reads. Adjacent windows may share a timestamp."""
    finished = manifest.definitions.started_at
    for read in (
        manifest.definitions,
        manifest.queues,
        manifest.exchanges,
        *(entry.listing for entry in manifest.queue_policy_reads or ()),
    ):
        if not finished <= read.started_at <= read.finished_at:
            raise AuditCaptureError("Inconsistent audit capture read windows")
        finished = read.finished_at


def _check_listing(path: _Endpoint, listing: AuditCaptureListing, items: Collection[_Resource]) -> None:
    if listing.path != path or not 1 <= listing.requested_page_size <= _MAX_PAGE_SIZE or not listing.pages:
        raise AuditCaptureError(f"Invalid pagination evidence for {path}")
    first = listing.pages[0]
    for number, page in enumerate(listing.pages, 1):
        if issue := _page_metadata_issue(first, page, number, listing.requested_page_size):
            raise AuditCaptureError(f"{issue} for {path} page {number}")
    if len(listing.pages) != max(1, first.page_count) or len(items) != first.filtered_count:
        raise AuditCaptureError(f"Incomplete pagination evidence for {path}")
    if len({(item.vhost, item.name) for item in items}) != len(items):
        raise AuditCaptureError(f"Duplicate resource identities in {path}")


def _read[T](call: Callable[[], T], path: _Endpoint, *, page: int | None = None) -> T:
    """Report the failed read without exposing broker response bodies or causes."""
    try:
        return call()
    except APIError as exc:
        failure = f"HTTP {exc.status_code}"
    except RabbitMQError as exc:
        failure = type(exc).__name__
    location = path if page is None else f"{path} page {page}"
    raise AuditCaptureError(f"Could not capture {location} ({failure})")


def _list_resources[T: _Resource](
    list_page: Callable[..., Page[T]], path: _Endpoint, page_size: int
) -> tuple[tuple[T, ...], AuditCaptureListing]:
    started_at = datetime.now(UTC)
    evidence: list[AuditCapturePage] = []
    resources: list[T] = []

    def fetch_page(number: int) -> Page[T]:
        return _read(partial(list_page, page=number, page_size=page_size), path, page=number)

    try:
        for page in _iter_resource_pages(fetch_page, path=path, page_size=page_size):
            evidence.append(
                AuditCapturePage(
                    page=page.page,
                    page_count=page.page_count,
                    page_size=page.page_size,
                    total_count=page.total_count,
                    filtered_count=page.filtered_count,
                    item_count=page.item_count,
                )
            )
            resources.extend(page.items)
    except MalformedResponseError as exc:
        # The iterator's errors identify the endpoint and page without including resources.
        failure = str(exc)
    else:
        return tuple(resources), AuditCaptureListing(
            path=path,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            requested_page_size=page_size,
            pages=tuple(evidence),
        )
    raise AuditCaptureError(failure)


def _has_policy_field(queue: QueueResponse, field: _PolicyField) -> bool:
    """A null is explicit evidence. Empty selector names are unavailable."""
    if field == "effective_policy_definition":
        return field in queue.model_fields_set
    return _policy_selection_captured(queue, field)


def _index_queue_policies(
    queues: tuple[QueueResponse, ...],
) -> tuple[dict[str, dict[str, QueueResponse]], set[str]]:
    """Group the validated cluster listing and identify vhosts with evidence gaps."""
    by_vhost: dict[str, dict[str, QueueResponse]] = defaultdict(dict)
    incomplete = set()
    for queue in queues:
        by_vhost[queue.vhost][queue.name] = queue
        if not all(_has_policy_field(queue, field) for field in _POLICY_FIELDS):
            incomplete.add(queue.vhost)
    return by_vhost, incomplete


def _check_queue_policy_reads(
    reads: tuple[AuditCaptureQueuePolicyRead, ...], queues: tuple[QueueResponse, ...], page_size: int
) -> None:
    by_vhost, incomplete = _index_queue_policies(queues)
    seen: set[str] = set()
    for read in reads:
        if read.vhost in seen or read.vhost not in by_vhost or not read.disable_stats:
            raise AuditCaptureError("Invalid vhost queue policy read")
        seen.add(read.vhost)
        rows = by_vhost[read.vhost]
        listing = read.listing
        _check_listing(_VHOST_QUEUES, listing, rows.values())
        if listing.requested_page_size != page_size:
            raise AuditCaptureError("Invalid vhost queue policy listing evidence")
        if not read.supplemented and read.vhost not in incomplete:
            raise AuditCaptureError("Unexpected vhost queue policy read")
        names: set[str] = set()
        for contribution in read.supplemented:
            row = rows.get(contribution.name)
            if (
                row is None
                or contribution.name in names
                or len(set(contribution.fields)) != len(contribution.fields)
                or not all(_has_policy_field(row, field) for field in contribution.fields)
            ):
                raise AuditCaptureError("Invalid supplemented queue policy fields")
            names.add(contribution.name)
    if incomplete - seen:
        raise AuditCaptureError("Missing vhost queue policy read")


def _merge_queue_policy_fields(
    primary: QueueResponse, supplemental: QueueResponse
) -> tuple[QueueResponse, tuple[_PolicyField, ...]]:
    """Fill field-level gaps without replacing the cluster observation or combining maps."""
    if (
        primary.type != supplemental.type
        or primary.durable != supplemental.durable
        or primary.auto_delete != supplemental.auto_delete
        or (
            primary.exclusive is not None
            and supplemental.exclusive is not None
            and primary.exclusive != supplemental.exclusive
        )
    ):
        raise AuditCaptureError("Inconsistent queue declarations between cluster and vhost listings")
    original = primary.model_dump(by_alias=True, exclude_unset=True)
    extra = supplemental.model_dump(by_alias=True, exclude_unset=True, include={"arguments", *_POLICY_FIELDS})
    # Both endpoints return the declaration arguments. A queue can be recreated
    # under the same name and type between reads. Preserve true versus 1 and absent versus null.
    if json.dumps(original["arguments"], sort_keys=True) != json.dumps(extra["arguments"], sort_keys=True):
        raise AuditCaptureError("Inconsistent queue arguments between cluster and vhost listings")
    added: list[_PolicyField] = []
    for field in _POLICY_FIELDS:
        if not _has_policy_field(supplemental, field):
            continue
        if not _has_policy_field(primary, field):
            original[field] = extra[field]
            added.append(field)
            continue
        # Compare literal JSON types (including true versus 1) independently of map order.
        if json.dumps(original[field], sort_keys=True) != json.dumps(extra[field], sort_keys=True):
            raise AuditCaptureError(f"Conflicting {field} between cluster and vhost queue listings")
    if not added:
        return primary, ()
    return QueueResponse.model_validate(original), tuple(added)


def _supplement_queue_policies(
    manager: QueueManager, queues: tuple[QueueResponse, ...], page_size: int
) -> tuple[tuple[QueueResponse, ...], tuple[AuditCaptureQueuePolicyRead, ...]]:
    by_vhost, needed = _index_queue_policies(queues)
    if not needed:
        return queues, ()
    reads = []
    for vhost in sorted(needed):
        rows, listing = _list_resources(
            partial(manager._for_vhost(vhost).list_page_by_vhost, disable_stats=True), _VHOST_QUEUES, page_size
        )
        primary = by_vhost[vhost]
        if len(rows) != len(primary) or any(row.vhost != vhost or row.name not in primary for row in rows):
            raise AuditCaptureError("Inconsistent queue identities between cluster and vhost listings")
        supplemented = []
        for row in rows:
            primary[row.name], fields = _merge_queue_policy_fields(primary[row.name], row)
            if fields:
                supplemented.append(AuditCaptureQueuePolicyFields(name=row.name, fields=fields))
        reads.append(
            AuditCaptureQueuePolicyRead(
                vhost=vhost, disable_stats=True, listing=listing, supplemented=tuple(supplemented)
            )
        )
    return tuple(by_vhost[queue.vhost][queue.name] for queue in queues), tuple(reads)


def _sanitize(bundle: _Bundle) -> _Bundle:
    try:
        sanitizer = CaptureSanitizer(bundle)
        return _Bundle.model_validate(
            {
                "manifest": bundle.manifest,
                "definitions": sanitizer.definitions(bundle.definitions),
                "queues": [sanitizer.queue(queue) for queue in bundle.queues],
                "exchanges": [sanitizer.exchange(exchange) for exchange in bundle.exchanges],
            }
        )
    except (TypeError, ValueError, RecursionError):
        pass
    raise AuditCaptureError("Could not sanitize audit capture")


class AuditCapture:
    """A sanitized set of audit inputs and their acquisition manifest.

    Obtain a capture from a client's collect_audit_capture() or load a
    saved one with AuditCapture.load().
    """

    def __init__(self, bundle: _Bundle) -> None:
        _check_provenance(bundle)
        self._bundle = bundle

    @classmethod
    def _collect(
        cls,
        admin: AdminManager,
        queues: QueueManager,
        exchanges: ExchangeManager,
        *,
        page_size: int,
        supplement_queue_policies: bool,
        overview_version: str | None,
        overview_cluster_name: str | None,
    ) -> AuditCapture:
        if type(page_size) is not int or not 1 <= page_size <= _MAX_PAGE_SIZE:
            raise AuditCaptureError(f"Capture page_size must be an integer from 1 to {_MAX_PAGE_SIZE}")
        if type(supplement_queue_policies) is not bool:
            raise AuditCaptureError("supplement_queue_policies must be a boolean")
        started_at = datetime.now(UTC)
        definitions = _read(admin.export_definitions, "/api/definitions")
        definitions_version = _definitions_version(definitions)
        if definitions_version and overview_version and definitions_version != overview_version:
            raise AuditCaptureError("Capture overview and definitions disagree on the broker version")
        definitions_read = AuditCaptureRead(
            path="/api/definitions", started_at=started_at, finished_at=datetime.now(UTC)
        )
        queue_rows, queue_read = _list_resources(queues.list_page, "/api/queues", page_size)
        exchange_rows, exchange_read = _list_resources(exchanges.list_page, "/api/exchanges", page_size)
        policy_reads = None
        if supplement_queue_policies:
            # Validation and encoding errors can include the original observation.
            with suppress(TypeError, ValueError, RecursionError):
                queue_rows, policy_reads = _supplement_queue_policies(queues, queue_rows, page_size)
            if policy_reads is None:
                raise AuditCaptureError("Could not supplement queue policy observations")
        broker_version = definitions_version or overview_version
        broker_version_source: Literal["definitions", "overview"] | None = None
        if definitions_version:
            broker_version_source = "definitions"
        elif overview_version:
            broker_version_source = "overview"
        cluster_name = definitions.cluster_name
        if cluster_name is None:
            cluster_name = definitions.original_cluster_name
        if cluster_name is None:
            cluster_name = overview_cluster_name
        manifest = AuditCaptureManifest(
            schema_version=_POLICY_READS_VERSION if supplement_queue_policies else 1,
            scope="cluster",
            cluster_id=definitions.internal_cluster_id,
            cluster_name=cluster_name,
            broker_version=broker_version,
            broker_version_source=broker_version_source,
            definitions=definitions_read,
            queues=queue_read,
            exchanges=exchange_read,
            queue_policy_reads=policy_reads,
        )
        bundle = _Bundle(manifest=manifest, definitions=definitions, queues=queue_rows, exchanges=exchange_rows)
        return cls(_sanitize(bundle))

    @property
    def manifest(self) -> AuditCaptureManifest:
        """Acquisition provenance for the definitions and observation pair."""
        return self._bundle.manifest

    def save(self, path: Path) -> None:
        """Publish a complete JSON bundle at a new path in an existing directory.

        The finished file becomes visible atomically. An existing file is
        preserved and an interrupted write may leave a private temporary file.

        Raises:
            AuditCaptureError: If the bundle cannot be published.
        """
        temporary_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=".audit-capture-", delete=False
            ) as output:
                temporary_path = Path(output.name)
                data = self._bundle.model_dump(mode="json", by_alias=True, exclude_unset=True)
                json.dump(data, output, ensure_ascii=False, allow_nan=False)
                output.flush()
                os.fsync(output.fileno())
            path.hardlink_to(temporary_path)
            return
        except FileExistsError:
            message = "Audit capture destination already exists"
        except (OSError, TypeError, ValueError, RecursionError):
            message = "Could not save audit capture"
        finally:
            if temporary_path is not None:
                with suppress(OSError):
                    temporary_path.unlink()
        raise AuditCaptureError(message)

    @classmethod
    def load(cls, path: Path) -> AuditCapture:
        """Open a version 1 or 2 bundle and validate the manifest and acquisition evidence.

        Raises:
            AuditCaptureError: If the file cannot be read or has an invalid
                schema, unsupported schema version, or inconsistent provenance
                or page evidence.
        """
        try:
            with path.open(encoding="utf-8") as source:
                bundle = _Bundle.model_validate(json.load(source))
        except (OSError, TypeError, ValueError, RecursionError):
            pass
        else:
            if bundle.manifest.definitions.path != "/api/definitions":
                raise AuditCaptureError("Invalid definitions endpoint in audit capture")
            _check_listing("/api/queues", bundle.manifest.queues, bundle.queues)
            _check_listing("/api/exchanges", bundle.manifest.exchanges, bundle.exchanges)
            return cls(_sanitize(bundle))
        raise AuditCaptureError("Could not load audit capture (expected a version 1 bundle or a version 2 bundle)")

    def to_auditor(
        self,
        *,
        in_cluster_amqp_hosts: Collection[str] = (),
        cluster_label: str | None = None,
        quorum_placement_default: QuorumPlacementDefault | None = None,
    ) -> ClusterAuditor:
        """Build an auditor from sanitized inputs and separately captured broker evidence.

        ``quorum_placement_default`` supplies a broker application setting from
        the capture window, when available.

        Raises:
            AuditCaptureError: If the saved evidence cannot construct a topology.
        """
        try:
            exchange_page = self.manifest.exchanges.pages[0]
            auditor = ClusterAuditor(
                self._bundle.definitions.model_copy(deep=True),
                queues=self._bundle.queues,
                exchanges=self._bundle.exchanges,
                in_cluster_amqp_hosts=in_cluster_amqp_hosts,
                cluster_label=cluster_label,
                quorum_placement_default=quorum_placement_default,
                _exchange_listing_complete=exchange_page.total_count == exchange_page.filtered_count,
            )
            auditor._observations_scope_limited = any(
                listing.pages[0].total_count != listing.pages[0].filtered_count
                for listing in (self.manifest.queues, self.manifest.exchanges)
            )
            if (
                not auditor.topology.captured_broker_versions
                and self.manifest.broker_version_source == "overview"
                and self.manifest.broker_version
            ):
                auditor._topology = replace(auditor.topology, captured_broker_versions=(self.manifest.broker_version,))
            return auditor
        except TopologyError as exc:
            failure = type(exc).__name__
        raise AuditCaptureError(f"Could not build a topology from audit capture ({failure})")
