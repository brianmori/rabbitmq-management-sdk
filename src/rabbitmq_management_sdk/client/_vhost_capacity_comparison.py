"""Compare retained vhost limits and captured queue counts offline."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rabbitmq_management_sdk.topology.comparison import (
    ComparisonEvidence,
    VhostCapacity,
    VhostCapacityChange,
    VhostCapacityComparison,
)
from rabbitmq_management_sdk.topology.vhost_permissions import VhostLimit, VhostLimitStatus

if TYPE_CHECKING:
    from typing import Literal

    from rabbitmq_management_sdk.client.capture_comparison import _Input
    from rabbitmq_management_sdk.client.cluster_auditor import ClusterAuditor
    from rabbitmq_management_sdk.topology.comparison import (
        ComparisonGap,
        DeclarationComparison,
        _VhostCapacityField,
    )


_UNAVAILABLE = VhostCapacity(VhostLimit(), VhostLimit(), None)


def _capacity_by_vhost(auditor: ClusterAuditor, *, queues_captured: bool) -> dict[str, VhostCapacity]:
    limits = {row.vhost: row for row in auditor.vhost_permissions_inventory().vhosts}
    queues = {row.vhost: row for row in auditor.queue_type_inventory().vhosts}
    capacity = {}
    for name in limits.keys() | queues.keys():
        limit = limits.get(name)
        queue = queues.get(name)
        count = None
        if queues_captured:
            count = queue.queue_count if queue is not None else 0
        capacity[name] = VhostCapacity(
            limit.max_queues if limit is not None else _UNAVAILABLE.max_queues,
            limit.max_connections if limit is not None else _UNAVAILABLE.max_connections,
            count,
        )
    return capacity


def _compare_fields(
    before: VhostCapacity | None, after: VhostCapacity | None
) -> tuple[tuple[_VhostCapacityField, ...], tuple[_VhostCapacityField, ...]]:
    left, right = before or _UNAVAILABLE, after or _UNAVAILABLE
    pairs: tuple[tuple[_VhostCapacityField, VhostLimit | int | None, VhostLimit | int | None], ...] = (
        ("max_queues", left.max_queues, right.max_queues),
        ("max_connections", left.max_connections, right.max_connections),
        ("captured_queue_count", left.captured_queue_count, right.captured_queue_count),
    )
    changed, indeterminate = [], []
    for name, old, new in pairs:
        if any(
            value is None or (isinstance(value, VhostLimit) and value.status is VhostLimitStatus.UNAVAILABLE)
            for value in (old, new)
        ):
            indeterminate.append(name)
        elif old != new:
            changed.append(name)
    return tuple(changed), tuple(indeterminate)


def compare_vhost_capacity(
    before: _Input,
    after: _Input,
    cluster_id: str,
    scope: frozenset[str] | None,
    scope_gaps: tuple[ComparisonGap, ...],
    vhosts: DeclarationComparison[str],
) -> VhostCapacityComparison:
    """Use the shared scope and each capture's independent limit and count evidence."""
    before_gaps, after_gaps = before.gaps("queues"), after.gaps("queues")
    queue_evidence = ComparisonEvidence(scope_gaps + before_gaps, scope_gaps + after_gaps)
    if scope is not None and not scope:
        return VhostCapacityComparison(evidence=queue_evidence)

    old = _capacity_by_vhost(before.auditor, queues_captured=not before_gaps)
    new = _capacity_by_vhost(after.auditor, queues_captured=not after_gaps)
    names = old.keys() | new.keys()
    if scope is not None:
        names &= scope
    declarations: dict[str, Literal["added", "removed"]] = dict.fromkeys(vhosts.added, "added")
    declarations.update((name, "removed") for name in vhosts.removed)

    rows = []
    for name in sorted(names):
        left, right = old.get(name), new.get(name)
        changed, indeterminate = _compare_fields(left, right)
        declaration_change = declarations.get(name)
        if changed or indeterminate or declaration_change is not None:
            rows.append(VhostCapacityChange(cluster_id, name, left, right, changed, indeterminate, declaration_change))
    return VhostCapacityComparison(tuple(rows), queue_evidence)
