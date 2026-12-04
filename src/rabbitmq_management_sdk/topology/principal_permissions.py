"""Group captured permission declarations by principal across all vhosts."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property
from types import MappingProxyType
from typing import TYPE_CHECKING

from rabbitmq_management_sdk.exceptions import TopologyValidationError
from rabbitmq_management_sdk.topology.vhost_permissions import VhostPermission, VhostTopicPermission

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rabbitmq_management_sdk.topology.models import ClusterTopology

_GRANT_PAIR_SIZE = 2


@dataclass(frozen=True, slots=True, order=True)
class CapturedUser:
    """The name and management tags retained from a user declaration."""

    name: str
    tags: tuple[str, ...]

    def __post_init__(self) -> None:
        """Validate the user projection and order tags by their exact strings."""
        if not isinstance(self.name, str):
            raise TopologyValidationError("CapturedUser.name must be a string")
        if not isinstance(self.tags, tuple) or any(not isinstance(tag, str) for tag in self.tags):
            raise TopologyValidationError("CapturedUser.tags must be a tuple of strings")
        object.__setattr__(self, "tags", tuple(sorted(self.tags)))


@dataclass(frozen=True, slots=True)
class PrincipalPermissions:
    """A principal's captured management tags and grants across all vhosts.

    Each grant is paired with its vhost. Grants are ordered by vhost then
    by the grant fields (exchange followed by patterns for topic grants).
    A grant collection is None when its section was omitted and an empty
    tuple when it was supplied without entries for this principal. Tags
    are None when no consistent user declaration is available.
    """

    principal: str
    tags: tuple[str, ...] | None = None
    permissions: tuple[tuple[str, VhostPermission], ...] | None = None
    topic_permissions: tuple[tuple[str, VhostTopicPermission], ...] | None = None

    def __post_init__(self) -> None:
        """Validate grant ownership and normalize the order of the evidence."""
        if not isinstance(self.principal, str):
            raise TopologyValidationError("PrincipalPermissions.principal must be a string")
        if self.tags is not None:
            object.__setattr__(self, "tags", CapturedUser(self.principal, self.tags).tags)
        for name, grants, grant_type in (
            ("permissions", self.permissions, VhostPermission),
            ("topic_permissions", self.topic_permissions, VhostTopicPermission),
        ):
            if grants is None:
                continue
            if not isinstance(grants, tuple) or any(
                not isinstance(pair, tuple)
                or len(pair) != _GRANT_PAIR_SIZE
                or not isinstance(pair[0], str)
                or not isinstance(pair[1], grant_type)
                or pair[1].principal != self.principal
                for pair in grants
            ):
                raise TopologyValidationError(
                    f"PrincipalPermissions.{name} must pair vhosts with this principal's grants"
                )
            object.__setattr__(self, name, tuple(sorted(grants)))


@dataclass(frozen=True)
class PrincipalPermissionsInventory:
    """Principal declarations in name order with independent section presence."""

    principals: tuple[PrincipalPermissions, ...] = ()
    users_captured: bool = False
    permissions_captured: bool = False
    topic_permissions_captured: bool = False

    def __post_init__(self) -> None:
        """Validate section presence and ensure one ordered row per principal."""
        if not all(
            isinstance(value, bool)
            for value in (self.users_captured, self.permissions_captured, self.topic_permissions_captured)
        ):
            raise TopologyValidationError("PrincipalPermissionsInventory section presence must be boolean")
        if not isinstance(self.principals, tuple) or any(
            not isinstance(row, PrincipalPermissions) for row in self.principals
        ):
            raise TopologyValidationError("PrincipalPermissionsInventory.principals must be a tuple of principal rows")
        if len({row.principal for row in self.principals}) != len(self.principals):
            raise TopologyValidationError("PrincipalPermissionsInventory principals must have distinct names")
        if any(
            (row.tags is not None and not self.users_captured)
            or (row.permissions is not None) != self.permissions_captured
            or (row.topic_permissions is not None) != self.topic_permissions_captured
            for row in self.principals
        ):
            raise TopologyValidationError("PrincipalPermissionsInventory rows must agree with section presence")
        object.__setattr__(self, "principals", tuple(sorted(self.principals, key=lambda row: row.principal)))

    @cached_property
    def by_principal(self) -> Mapping[str, PrincipalPermissions]:
        """Expose the same ordered rows in a read-only lookup by exact name."""
        return MappingProxyType({row.principal: row for row in self.principals})

    def __reduce__(
        self,
    ) -> tuple[type[PrincipalPermissionsInventory], tuple[tuple[PrincipalPermissions, ...], bool, bool, bool]]:
        """Transfer immutable rows and rebuild the derived index on use."""
        return (
            type(self),
            (self.principals, self.users_captured, self.permissions_captured, self.topic_permissions_captured),
        )


def build_principal_permissions_inventory(topology: ClusterTopology) -> PrincipalPermissionsInventory:
    """Join the user projection with existing grant records by exact principal name."""
    vhost_inventory = topology.vhost_permissions
    tags: dict[str, set[tuple[str, ...]]] = defaultdict(set)
    permissions: dict[str, list[tuple[str, VhostPermission]]] = defaultdict(list)
    topics: dict[str, list[tuple[str, VhostTopicPermission]]] = defaultdict(list)
    for user in topology.captured_users or ():
        tags[user.name].add(user.tags)
    for vhost in vhost_inventory.vhosts:
        for permission in vhost.permissions or ():
            permissions[permission.principal].append((vhost.vhost, permission))
        for topic_permission in vhost.topic_permissions or ():
            topics[topic_permission.principal].append((vhost.vhost, topic_permission))

    names = tags.keys() | permissions.keys() | topics.keys()
    return PrincipalPermissionsInventory(
        principals=tuple(
            PrincipalPermissions(
                name,
                next(iter(tags[name])) if len(tags[name]) == 1 else None,
                tuple(permissions[name]) if vhost_inventory.permissions_captured else None,
                tuple(topics[name]) if vhost_inventory.topic_permissions_captured else None,
            )
            for name in names
        ),
        users_captured=topology.captured_users is not None,
        permissions_captured=vhost_inventory.permissions_captured,
        topic_permissions_captured=vhost_inventory.topic_permissions_captured,
    )
