"""Combine concrete publish checks with established and conditional queue routes."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from rabbitmq_management_sdk.exceptions import TopologyAnalysisError
from rabbitmq_management_sdk.topology.models import NodeId, NodeKind
from rabbitmq_management_sdk.topology.ordering import node_sort_key
from rabbitmq_management_sdk.topology.permission_operations import (
    PermissionOperationApplicability,
    PermissionOperationBatch,
    PermissionOperationGap,
    PermissionOperationStatus,
)
from rabbitmq_management_sdk.topology.routing import _ExchangeRouter

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import JsonValue

    from rabbitmq_management_sdk.topology.models import ClusterTopology
    from rabbitmq_management_sdk.topology.permission_operations import PermissionOperationResult
    from rabbitmq_management_sdk.topology.routing import RoutingIssue


class PublicationQueueStatus(StrEnum):
    """Combined permission and route evidence for one queue."""

    REACHABLE = "reachable"
    UNREACHABLE = "unreachable"
    UNDETERMINED = "undetermined"


@dataclass(frozen=True, slots=True)
class PublicationReachability:
    """One publish explanation with independent structural routing evidence.

    Open branches can coexist with established destinations. Conditional
    destinations exclude queues already reached by an established route.
    """

    permission: PermissionOperationResult
    origin: NodeId
    established_destinations: tuple[NodeId, ...] = ()
    conditional_destinations: tuple[NodeId, ...] = ()
    open_branch: bool = False
    issues: tuple[RoutingIssue, ...] = ()

    @property
    def reachable_queues(self) -> tuple[NodeId, ...]:
        """Return established destinations with a modeled permission pass."""
        if (
            self.permission.status == PermissionOperationStatus.PASS
            and self.permission.applicability == PermissionOperationApplicability.APPLICABLE
        ):
            return self.established_destinations
        return ()

    def status_for(self, queue: NodeId) -> PublicationQueueStatus:
        """Evaluate a queue identity in this publication's cluster and vhost."""
        if (
            not isinstance(queue, NodeId)
            or queue.kind != NodeKind.QUEUE
            or (queue.cluster_id, queue.vhost) != (self.origin.cluster_id, self.origin.vhost)
        ):
            raise TopologyAnalysisError("Queue must belong to the publication's cluster and vhost")
        return self._queue_status(queue in self.established_destinations, queue in self.conditional_destinations)

    def _queue_status(self, established: bool, conditional: bool) -> PublicationQueueStatus:
        applicability = self.permission.applicability
        if (
            self.permission.status == PermissionOperationStatus.FAIL
            or applicability == PermissionOperationApplicability.INAPPLICABLE
        ):
            return PublicationQueueStatus.UNREACHABLE
        if applicability != PermissionOperationApplicability.APPLICABLE:
            return PublicationQueueStatus.UNDETERMINED
        if established and self.permission.status == PermissionOperationStatus.PASS:
            return PublicationQueueStatus.REACHABLE
        if established or conditional or self.open_branch:
            return PublicationQueueStatus.UNDETERMINED
        return PublicationQueueStatus.UNREACHABLE


@dataclass(frozen=True, slots=True)
class PublicationQueueChange:
    """Before and after reachability of a queue evidenced on either side."""

    queue: NodeId
    before: PublicationQueueStatus
    after: PublicationQueueStatus


@dataclass(frozen=True, slots=True)
class PublicationReachabilityComparison:
    """One question with both explanations and canonically ordered queue rows."""

    before: PublicationReachability
    after: PublicationReachability
    queues: tuple[PublicationQueueChange, ...]

    @property
    def gained(self) -> tuple[NodeId, ...]:
        """Return queues with a confirmed negative-to-positive transition."""
        return tuple(
            row.queue
            for row in self.queues
            if row.before == PublicationQueueStatus.UNREACHABLE and row.after == PublicationQueueStatus.REACHABLE
        )

    @property
    def lost(self) -> tuple[NodeId, ...]:
        """Return queues with a confirmed positive-to-negative transition."""
        return tuple(
            row.queue
            for row in self.queues
            if row.before == PublicationQueueStatus.REACHABLE and row.after == PublicationQueueStatus.UNREACHABLE
        )

    @property
    def undetermined(self) -> tuple[PublicationQueueChange, ...]:
        """Return rows with insufficient evidence on either side."""
        return tuple(row for row in self.queues if PublicationQueueStatus.UNDETERMINED in (row.before, row.after))


def validate_publication_batch(batch: PermissionOperationBatch) -> None:
    """Require the bounded permission batch and publish question shape."""
    if not isinstance(batch, PermissionOperationBatch) or any(q.operation != "basic.publish" for q in batch.questions):
        raise TopologyAnalysisError(
            "publication_reachability requires a PermissionOperationBatch of basic.publish questions"
        )


def evaluate_publication_reachability(
    topology: ClusterTopology,
    permissions: tuple[PermissionOperationResult, ...],
    *,
    cluster_id: str | None,
    opaque_arguments: Callable[[JsonValue], bool],
) -> tuple[PublicationReachability, ...]:
    """Trace only queried origins, preserving structural evidence independently."""

    def mapped(node: NodeId) -> NodeId:
        return replace(node, cluster_id=cluster_id)

    router = None
    results = []
    for permission in permissions:
        question = permission.question
        assert question.exchange is not None
        origin = NodeId(question.vhost, question.exchange, NodeKind.EXCHANGE, cluster_id)
        if PermissionOperationGap.OUTSIDE_VHOST_SCOPE in permission.gaps:
            results.append(PublicationReachability(permission, origin, open_branch=True))
            continue
        if router is None:
            router = _ExchangeRouter(
                topology,
                publication_vhosts=frozenset(vhost.name for vhost in topology.vhosts),
                opaque_arguments=opaque_arguments,
            )
        evidence = router.trace(replace(origin, cluster_id=topology.cluster_id), question.routing_key)

        results.append(
            PublicationReachability(
                permission,
                origin,
                tuple(sorted(map(mapped, evidence.destinations), key=node_sort_key)),
                tuple(
                    sorted(map(mapped, evidence.conditional_destinations - evidence.destinations), key=node_sort_key)
                ),
                evidence.open_branch,
                tuple(
                    sorted(
                        (replace(issue, resource=mapped(issue.resource)) for issue in evidence.issues),
                        key=lambda issue: (node_sort_key(issue.resource), issue.reason.value),
                    )
                ),
            )
        )
    return tuple(results)


def compare_publication_results(
    before: PublicationReachability, after: PublicationReachability
) -> PublicationReachabilityComparison:
    """Compare only destinations evidenced on at least one side."""
    established_before, established_after = set(before.established_destinations), set(after.established_destinations)
    conditional_before, conditional_after = set(before.conditional_destinations), set(after.conditional_destinations)
    candidates = established_before | established_after | conditional_before | conditional_after
    return PublicationReachabilityComparison(
        before,
        after,
        tuple(
            PublicationQueueChange(
                queue,
                before._queue_status(queue in established_before, queue in conditional_before),
                after._queue_status(queue in established_after, queue in conditional_after),
            )
            for queue in sorted(candidates, key=node_sort_key)
        ),
    )
