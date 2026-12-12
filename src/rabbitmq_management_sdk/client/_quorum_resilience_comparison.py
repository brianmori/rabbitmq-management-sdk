"""Compare captured quorum placement and explicit scenario evidence offline."""

from __future__ import annotations

from dataclasses import replace
from itertools import chain
from typing import TYPE_CHECKING

from rabbitmq_management_sdk.topology.comparison import (
    QuorumEvidenceChanges,
    QuorumFailureDomainChange,
    QuorumFailureScenarioComparison,
    QuorumPlacementEvidence,
    QuorumQueueDeclarationChange,
    QuorumQueueFailureChange,
    QuorumQueueResilienceChange,
    QuorumResilienceComparison,
)
from rabbitmq_management_sdk.topology.models import QueueNode, QuorumPlacement
from rabbitmq_management_sdk.topology.ordering import node_sort_key

if TYPE_CHECKING:
    from collections.abc import Iterable

    from rabbitmq_management_sdk.client.capture_comparison import _Input
    from rabbitmq_management_sdk.client.cluster_auditor import ClusterAuditor
    from rabbitmq_management_sdk.topology.comparison import DeclarationComparison, QuorumResilienceComparisonRequest
    from rabbitmq_management_sdk.topology.models import NodeId
    from rabbitmq_management_sdk.topology.quorum_resilience import QuorumQueueFailureImpact, QuorumResilienceReport


_NO_FIELD_CHANGES = QuorumEvidenceChanges()


def _field_changes(values: Iterable[tuple[str, object, object]]) -> QuorumEvidenceChanges:
    changed: list[str] = []
    gained: list[str] = []
    lost: list[str] = []
    unavailable: list[str] = []
    for name, before, after in values:
        if before is None:
            (unavailable if after is None else gained).append(name)
        elif after is None:
            lost.append(name)
        elif before != after:
            changed.append(name)
    return QuorumEvidenceChanges(tuple(changed), tuple(gained), tuple(lost), tuple(unavailable))


def _placement_by_queue(
    report: QuorumResilienceReport, cluster_id: str, scope: frozenset[str] | None
) -> dict[NodeId, QuorumPlacementEvidence]:
    return {
        replace(row.queue.id, cluster_id=cluster_id): QuorumPlacementEvidence(
            row.queue.quorum_placement or QuorumPlacement(), row.required_majority, row.observed_failure_margin
        )
        for row in report.queues
        if scope is None or row.queue.id.vhost in scope
    }


def _placement_changes(before: QuorumPlacementEvidence, after: QuorumPlacementEvidence) -> QuorumEvidenceChanges:
    left, right = before.placement, after.placement
    return _field_changes(
        (
            ("members", left.members or None, right.members or None),
            ("online_members", left.online_members, right.online_members),
            ("leader", left.leader, right.leader),
            ("required_majority", before.required_majority, after.required_majority),
            ("observed_failure_margin", before.observed_failure_margin, after.observed_failure_margin),
        )
    )


def _impact_changes(before: QuorumQueueFailureImpact, after: QuorumQueueFailureImpact) -> QuorumEvidenceChanges:
    return _field_changes(
        (
            ("affected", before.affected, after.affected),
            ("leader_failed", before.leader_failed, after.leader_failed),
            ("failed_members", before.failed_members, after.failed_members),
            ("unmapped_members", before.unmapped_members, after.unmapped_members),
            (
                "member_majority_after_failure",
                before.member_majority_after_failure,
                after.member_majority_after_failure,
            ),
            (
                "observed_online_majority_after_failure",
                before.observed_online_majority_after_failure,
                after.observed_online_majority_after_failure,
            ),
            (
                "observed_failure_margin_after_failure",
                before.observed_failure_margin_after_failure,
                after.observed_failure_margin_after_failure,
            ),
        )
    )


def _captured_queue_type(auditor: ClusterAuditor, queue: NodeId) -> str | None:
    node = auditor.topology.nodes_by_id.get(replace(queue, cluster_id=auditor.cluster_id))
    return node.queue_type if isinstance(node, QueueNode) else None


def _declaration_changes(
    before: _Input, after: _Input, declarations: DeclarationComparison[NodeId], one_sided: set[NodeId]
) -> dict[NodeId, QuorumQueueDeclarationChange]:
    if before.gaps("queues") or after.gaps("queues"):
        return {}

    presence_changes = set(declarations.added) | set(declarations.removed)
    changes = {}
    for queue in one_sided:
        old = _captured_queue_type(before.auditor, queue)
        new = _captured_queue_type(after.auditor, queue)
        if queue in presence_changes or (old is not None and new is not None and old != new):
            changes[queue] = QuorumQueueDeclarationChange(old, new)
    return changes


def _domain_changes(
    placements: Iterable[QuorumPlacementEvidence], before: dict[str, str], after: dict[str, str]
) -> tuple[QuorumFailureDomainChange, ...]:
    brokers: set[str] = set()
    for row in placements:
        placement = row.placement
        brokers.update(placement.members or ())
        brokers.update(placement.online_members or ())
        if placement.leader is not None:
            brokers.add(placement.leader)
    return tuple(
        QuorumFailureDomainChange(broker, left, right)
        for broker in sorted(brokers)
        if (left := before.get(broker)) != (right := after.get(broker))
    )


def _scenario_changes(
    before: QuorumResilienceReport, after: QuorumResilienceReport, queues: tuple[NodeId, ...], cluster_id: str
) -> tuple[QuorumFailureScenarioComparison, ...]:
    later = {item.scenario: item for item in after.scenarios}
    scoped = set(queues)
    result = []
    for scenario in before.scenarios:
        left, right = (
            {
                queue: replace(row, queue=queue)
                for row in item.queues
                if (queue := replace(row.queue, cluster_id=cluster_id)) in scoped
            }
            for item in (scenario, later[scenario.scenario])
        )
        rows = []
        for queue in queues:
            old, new = left.get(queue), right.get(queue)
            fields = _impact_changes(old, new) if old is not None and new is not None else _NO_FIELD_CHANGES
            if old is None or new is None or fields != _NO_FIELD_CHANGES:
                rows.append(QuorumQueueFailureChange(queue, old, new, fields))
        result.append(QuorumFailureScenarioComparison(scenario.scenario, tuple(rows)))
    return tuple(result)


def compare_quorum_resilience(
    before: _Input,
    after: _Input,
    request: QuorumResilienceComparisonRequest,
    cluster_id: str,
    scope: frozenset[str] | None,
    declarations: DeclarationComparison[NodeId],
) -> QuorumResilienceComparison:
    """Evaluate both sides once and compare the retained evidence within scope."""
    before_domains, after_domains = dict(request.before_failure_domains), dict(request.after_failure_domains)
    before_report = before.auditor.quorum_resilience(failure_domains=before_domains, scenarios=request.scenarios)
    after_report = after.auditor.quorum_resilience(failure_domains=after_domains, scenarios=request.scenarios)
    old = _placement_by_queue(before_report, cluster_id, scope)
    new = _placement_by_queue(after_report, cluster_id, scope)
    queues = tuple(sorted(old.keys() | new.keys(), key=node_sort_key))
    declaration_changes = _declaration_changes(before, after, declarations, old.keys() ^ new.keys())

    rows = []
    for queue in queues:
        left, right = old.get(queue), new.get(queue)
        fields = _placement_changes(left, right) if left is not None and right is not None else _NO_FIELD_CHANGES
        if left is None or right is None or fields != _NO_FIELD_CHANGES:
            rows.append(QuorumQueueResilienceChange(queue, left, right, fields, declaration_changes.get(queue)))

    return QuorumResilienceComparison(
        queues=tuple(rows),
        failure_domains=_domain_changes(chain(old.values(), new.values()), before_domains, after_domains),
        scenarios=_scenario_changes(before_report, after_report, queues, cluster_id),
        evidence=declarations.evidence,
    )
