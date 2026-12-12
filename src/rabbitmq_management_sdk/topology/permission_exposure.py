"""Summarize the scope and literal wildcard fields of captured grants."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from rabbitmq_management_sdk.topology.vhost_permissions import VhostPermission, VhostTopicPermission

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from rabbitmq_management_sdk.topology.principal_permissions import PrincipalPermissionsInventory

type _Grant = VhostPermission | VhostTopicPermission


@dataclass(frozen=True, slots=True)
class CapturedPermissionId:
    """A captured grant identity with the cluster ID when available."""

    cluster_id: str | None
    vhost: str
    principal: str
    exchange: str | None = None

    @property
    def kind(self) -> Literal["ordinary", "topic"]:
        """Distinguish ordinary grants from topic grants, including empty exchange names."""
        return "ordinary" if self.exchange is None else "topic"


@dataclass(frozen=True, slots=True)
class PermissionWildcardField:
    """A field containing the literal pattern `.*` and its source declaration."""

    identity: CapturedPermissionId
    field: Literal["configure", "write", "read"]
    declaration: _Grant


@dataclass(frozen=True, slots=True)
class PermissionGrantConflict:
    """Distinct declarations and their candidate wildcard fields for one identity."""

    identity: CapturedPermissionId
    candidates: tuple[_Grant, ...]
    wildcard_fields: tuple[PermissionWildcardField, ...]


@dataclass(frozen=True, slots=True)
class PrincipalPermissionExposure:
    """Captured grant scope, confirmed wildcard fields, and conflicts for one principal.

    None marks an omitted grant section or unavailable tags. Conflicting
    grant identities contribute to the scope and retain their wildcard fields
    in conflicts. The ordinary and topic wildcard collections describe
    identities with one distinct declaration.
    """

    principal: str
    tags: tuple[str, ...] | None
    ordinary_vhosts: tuple[str, ...] | None
    topic_exchanges: tuple[tuple[str, str], ...] | None
    ordinary_wildcard_fields: tuple[PermissionWildcardField, ...] | None
    topic_wildcard_fields: tuple[PermissionWildcardField, ...] | None
    conflicts: tuple[PermissionGrantConflict, ...] = ()

    @property
    def captured_ordinary_grant_count(self) -> int | None:
        """Count distinct vhosts with a captured ordinary grant."""
        return None if self.ordinary_vhosts is None else len(self.ordinary_vhosts)

    @property
    def captured_topic_grant_count(self) -> int | None:
        """Count distinct vhost and exchange pairs with a captured topic grant."""
        return None if self.topic_exchanges is None else len(self.topic_exchanges)

    @property
    def captured_ordinary_wildcard_count(self) -> int | None:
        """Count confirmed literal wildcard fields in captured ordinary grants."""
        return None if self.ordinary_wildcard_fields is None else len(self.ordinary_wildcard_fields)

    @property
    def captured_topic_wildcard_count(self) -> int | None:
        """Count confirmed literal wildcard fields in captured topic grants."""
        return None if self.topic_wildcard_fields is None else len(self.topic_wildcard_fields)


@dataclass(frozen=True)
class PermissionExposureReport:
    """Per-principal captured scope with independent section presence."""

    cluster_id: str | None = None
    principals: tuple[PrincipalPermissionExposure, ...] = ()
    users_captured: bool = False
    permissions_captured: bool = False
    topic_permissions_captured: bool = False

    @cached_property
    def by_principal(self) -> Mapping[str, PrincipalPermissionExposure]:
        """Expose the rows in a read-only lookup by exact principal name."""
        return MappingProxyType({row.principal: row for row in self.principals})

    def __reduce__(
        self,
    ) -> tuple[
        type[PermissionExposureReport], tuple[str | None, tuple[PrincipalPermissionExposure, ...], bool, bool, bool]
    ]:
        """Transfer the values and rebuild the derived lookup on demand."""
        return (
            type(self),
            (
                self.cluster_id,
                self.principals,
                self.users_captured,
                self.permissions_captured,
                self.topic_permissions_captured,
            ),
        )


def _wildcard_fields(identity: CapturedPermissionId, declaration: _Grant) -> Iterator[PermissionWildcardField]:
    if isinstance(declaration, VhostPermission) and declaration.configure_is_wildcard:
        yield PermissionWildcardField(identity, "configure", declaration)
    if declaration.write_is_wildcard:
        yield PermissionWildcardField(identity, "write", declaration)
    if declaration.read_is_wildcard:
        yield PermissionWildcardField(identity, "read", declaration)


def _summarize_category(
    grants: tuple[tuple[str, _Grant], ...] | None, cluster_id: str | None
) -> tuple[
    tuple[CapturedPermissionId, ...] | None,
    tuple[PermissionWildcardField, ...] | None,
    tuple[PermissionGrantConflict, ...],
]:
    if grants is None:
        return None, None, ()

    # Preserve the inventory's vhost, exchange and pattern ordering while deduplicating.
    grouped: dict[CapturedPermissionId, dict[_Grant, None]] = defaultdict(dict)
    for vhost, declaration in grants:
        exchange = declaration.exchange if isinstance(declaration, VhostTopicPermission) else None
        identity = CapturedPermissionId(cluster_id, vhost, declaration.principal, exchange)
        grouped[identity][declaration] = None

    confirmed: list[PermissionWildcardField] = []
    conflicts: list[PermissionGrantConflict] = []
    for identity, group in grouped.items():
        candidates = tuple(group)
        fields = tuple(field for candidate in candidates for field in _wildcard_fields(identity, candidate))
        if len(candidates) > 1:
            conflicts.append(PermissionGrantConflict(identity, candidates, fields))
        else:
            confirmed.extend(fields)
    return tuple(grouped), tuple(confirmed), tuple(conflicts)


def build_permission_exposure(
    inventory: PrincipalPermissionsInventory, cluster_id: str | None
) -> PermissionExposureReport:
    """Project ordered grant facts from the retained principal inventory."""
    rows = []
    for principal in inventory.principals:
        ordinary, ordinary_fields, ordinary_conflicts = _summarize_category(principal.permissions, cluster_id)
        topic, topic_fields, topic_conflicts = _summarize_category(principal.topic_permissions, cluster_id)
        rows.append(
            PrincipalPermissionExposure(
                principal=principal.principal,
                tags=principal.tags,
                ordinary_vhosts=None if ordinary is None else tuple(identity.vhost for identity in ordinary),
                topic_exchanges=None
                if topic is None
                else tuple((identity.vhost, identity.exchange) for identity in topic if identity.exchange is not None),
                ordinary_wildcard_fields=ordinary_fields,
                topic_wildcard_fields=topic_fields,
                conflicts=ordinary_conflicts + topic_conflicts,
            )
        )
    return PermissionExposureReport(
        cluster_id=cluster_id,
        principals=tuple(rows),
        users_captured=inventory.users_captured,
        permissions_captured=inventory.permissions_captured,
        topic_permissions_captured=inventory.topic_permissions_captured,
    )
