"""Project retained grant deltas and compare captured management tags."""

from __future__ import annotations

from collections import defaultdict
from itertools import chain
from typing import TYPE_CHECKING

from rabbitmq_management_sdk.topology.comparison import (
    ComparisonEvidence,
    ComparisonGap,
    ManagementTagChange,
    PermissionComparison,
    PermissionExposureComparison,
    PermissionExposureCounts,
    PermissionFieldChange,
    PrincipalPermissionExposureChange,
)
from rabbitmq_management_sdk.topology.vhost_permissions import VhostPermission, VhostTopicPermission

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from rabbitmq_management_sdk.client.cluster_auditor import ClusterAuditor
    from rabbitmq_management_sdk.topology.comparison import PermissionChange, _PermissionField
    from rabbitmq_management_sdk.topology.permission_exposure import PermissionExposureReport


def _group_grant_deltas[T: (VhostPermission, VhostTopicPermission)](
    delta: PermissionComparison[T],
) -> dict[str, PermissionComparison[T]]:
    def group(rows: tuple[PermissionChange[T], ...]) -> dict[str, list[PermissionChange[T]]]:
        result: dict[str, list[PermissionChange[T]]] = defaultdict(list)
        for row in rows:
            result[row.identity.principal].append(row)
        return result

    added, removed, changed, ambiguous = (
        group(rows) for rows in (delta.added, delta.removed, delta.changed, delta.ambiguous)
    )
    return {
        principal: PermissionComparison(
            added=tuple(added.get(principal, ())),
            removed=tuple(removed.get(principal, ())),
            changed=tuple(changed.get(principal, ())),
            ambiguous=tuple(ambiguous.get(principal, ())),
        )
        for principal in added.keys() | removed.keys() | changed.keys() | ambiguous.keys()
    }


def _patterns(grant: VhostPermission | VhostTopicPermission | None) -> dict[_PermissionField, str]:
    if grant is None:
        return {}
    values: dict[_PermissionField, str] = {}
    if isinstance(grant, VhostPermission):
        values["configure"] = grant.configure_pattern
    values["write"] = grant.write_pattern
    values["read"] = grant.read_pattern
    return values


def _field_changes[T: (VhostPermission, VhostTopicPermission)](
    deltas: PermissionComparison[T],
) -> Iterator[PermissionFieldChange]:
    changes = sorted(
        chain(deltas.added, deltas.removed, deltas.changed),
        key=lambda row: (row.identity.vhost, row.identity.exchange or ""),
    )
    for row in changes:
        if row.before is None or row.after is None or len(row.before) > 1 or len(row.after) > 1:
            continue
        before = _patterns(row.before[0] if row.before else None)
        after = _patterns(row.after[0] if row.after else None)
        for name in before or after:
            left, right = before.get(name), after.get(name)
            if left != right:
                yield PermissionFieldChange(row.identity, name, left, right)


def _topic_pairs(rows: Iterable[PermissionChange[VhostTopicPermission]]) -> tuple[tuple[str, str], ...]:
    return tuple((row.identity.vhost, row.identity.exchange) for row in rows if row.identity.exchange is not None)


def _scoped_counts(
    report: PermissionExposureReport, principal: str, scope: frozenset[str] | None
) -> PermissionExposureCounts:
    def count(vhosts: Iterable[str], captured: bool) -> int | None:
        return sum(1 for vhost in vhosts if scope is None or vhost in scope) if captured else None

    row = report.by_principal.get(principal)
    ordinary = row.ordinary_vhosts or () if row is not None else ()
    topic = row.topic_exchanges or () if row is not None else ()
    ordinary_fields = row.ordinary_wildcard_fields or () if row is not None else ()
    topic_fields = row.topic_wildcard_fields or () if row is not None else ()
    return PermissionExposureCounts(
        captured_ordinary_grant_count=count(ordinary, report.permissions_captured),
        captured_topic_grant_count=count((vhost for vhost, _ in topic), report.topic_permissions_captured),
        captured_ordinary_wildcard_count=count(
            (field.identity.vhost for field in ordinary_fields), report.permissions_captured
        ),
        captured_topic_wildcard_count=count(
            (field.identity.vhost for field in topic_fields), report.topic_permissions_captured
        ),
    )


def _tag_evidence(
    report: PermissionExposureReport, principal: str, user_declared: bool
) -> tuple[tuple[str, ...] | None, tuple[ComparisonGap, ...]]:
    row = report.by_principal.get(principal)
    if row is not None and row.tags is not None:
        return row.tags, ()
    if not report.users_captured:
        return None, (ComparisonGap.USERS_NOT_CAPTURED,)
    gap = ComparisonGap.AMBIGUOUS_DECLARATION if user_declared else ComparisonGap.USER_NOT_DECLARED
    return None, (gap,)


def compare_permission_exposure(
    before: ClusterAuditor,
    after: ClusterAuditor,
    permissions: PermissionComparison[VhostPermission],
    topic_permissions: PermissionComparison[VhostTopicPermission],
    scope: frozenset[str] | None,
) -> PermissionExposureComparison:
    """Compare grant exposure and tags using the retained capture evidence."""
    old, new = before.permission_exposure(), after.permission_exposure()
    old_users = {user.name for user in before.topology.captured_users or ()}
    new_users = {user.name for user in after.topology.captured_users or ()}
    ordinary = _group_grant_deltas(permissions)
    topic = _group_grant_deltas(topic_permissions)
    empty_ordinary: PermissionComparison[VhostPermission] = PermissionComparison()
    empty_topic: PermissionComparison[VhostTopicPermission] = PermissionComparison()

    rows = []
    for principal in sorted(old_users | new_users | ordinary.keys() | topic.keys()):
        left, left_gaps = _tag_evidence(old, principal, principal in old_users)
        right, right_gaps = _tag_evidence(new, principal, principal in new_users)
        tags = None
        if left is None or right is None or set(left) != set(right):
            tags = ManagementTagChange(left, right, ComparisonEvidence(left_gaps, right_gaps))
        if tags is None and principal not in ordinary and principal not in topic:
            continue

        ordinary_rows = ordinary.get(principal, empty_ordinary)
        topic_rows = topic.get(principal, empty_topic)
        rows.append(
            PrincipalPermissionExposureChange(
                principal=principal,
                before=_scoped_counts(old, principal, scope),
                after=_scoped_counts(new, principal, scope),
                ordinary_vhosts_added=tuple(row.identity.vhost for row in ordinary_rows.added),
                ordinary_vhosts_removed=tuple(row.identity.vhost for row in ordinary_rows.removed),
                topic_exchanges_added=_topic_pairs(topic_rows.added),
                topic_exchanges_removed=_topic_pairs(topic_rows.removed),
                fields=(*_field_changes(ordinary_rows), *_field_changes(topic_rows)),
                ambiguous_permissions=ordinary_rows.ambiguous,
                ambiguous_topic_permissions=topic_rows.ambiguous,
                management_tags=tags,
            )
        )

    return PermissionExposureComparison(
        principals=tuple(rows),
        permissions_evidence=permissions.evidence,
        topic_permissions_evidence=topic_permissions.evidence,
        users_evidence=ComparisonEvidence(
            before=() if old.users_captured else (ComparisonGap.USERS_NOT_CAPTURED,),
            after=() if new.users_captured else (ComparisonGap.USERS_NOT_CAPTURED,),
        ),
    )
