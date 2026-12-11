"""Audit effective dead-letter configuration and captured routing evidence."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, cast

from rabbitmq_management_sdk.exceptions import TopologyValidationError
from rabbitmq_management_sdk.topology.models import (
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    ConfigurationValue,
    EdgeKind,
    NodeId,
    NodeKind,
    QueueNode,
)
from rabbitmq_management_sdk.topology.ordering import node_sort_key
from rabbitmq_management_sdk.topology.queue_configuration import _comparable_setting
from rabbitmq_management_sdk.topology.routing import RoutingUncertainty, _ExchangeRouter

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from rabbitmq_management_sdk.topology.models import ClusterTopology, TopologyEdge


class DeadLetterCoverageStatus(StrEnum):
    """Configuration outcomes, independent of operational severity."""

    NO_DLX = "no_dlx"
    MISSING_EXCHANGE = "missing_exchange"
    NO_DESTINATION = "no_destination"
    DESTINATION_POSSIBLE = "destination_possible"
    UNDETERMINED = "undetermined"
    NOT_APPLICABLE = "not_applicable"


class DeadLetterUncertainty(StrEnum):
    """Reasons that captured data cannot settle a routing decision."""

    ROUTING_KEY_NOT_CAPTURED = "routing_key_not_captured"
    MESSAGE_HEADERS_NOT_CAPTURED = "message_headers_not_captured"
    UNSUPPORTED_ROUTING_SEMANTICS = "unsupported_routing_semantics"
    MISSING_RESOURCE = "missing_resource"
    BINDINGS_NOT_CAPTURED = "bindings_not_captured"
    INCOMPLETE_BINDING = "incomplete_binding"
    UNSUPPORTED_QUEUE_TYPE = "unsupported_queue_type"
    CONFLICTING_ROUTES = "conflicting_routes"
    POLICY_SELECTION_NOT_CAPTURED = "policy_selection_not_captured"
    EXCHANGE_ARGUMENTS_NOT_CAPTURED = "exchange_arguments_not_captured"
    DLX_ROUTE_NOT_CAPTURED = "dlx_route_not_captured"


@dataclass(frozen=True, slots=True)
class DeadLetterRoutingIssue:
    """One unresolved routing decision and the resource it concerns."""

    resource: NodeId
    reason: DeadLetterUncertainty

    def __post_init__(self) -> None:
        if not isinstance(self.resource, NodeId):
            raise TopologyValidationError("DeadLetterRoutingIssue.resource must be NodeId")
        if not isinstance(self.reason, DeadLetterUncertainty):
            raise TopologyValidationError("DeadLetterRoutingIssue.reason must be DeadLetterUncertainty")


@dataclass(frozen=True, slots=True)
class DeadLetterCoverage:
    """Effective DLX settings and routing evidence for one captured queue.

    ``destinations`` contains declared queues reached without relying on an
    unknown routing decision. ``destination_possible`` establishes at least
    one such route, not runtime delivery or completeness of the destination
    list. ``issues`` can accompany it when other branches remain unresolved.
    With no established destination, unresolved branches yield ``undetermined``.

    For a captured DLX route, a ``None`` routing key leaves the original
    message keys unknown. An empty string is a configured key. With an
    uncaptured DLX route, coverage retains an established exchange
    name and leaves the routing key unavailable. Terminal and intentional
    discard queues are retained. Streams are explicitly ``not_applicable``.
    """

    queue: QueueNode
    status: DeadLetterCoverageStatus
    dead_letter_exchange: NodeId | None = None
    routing_key: str | None = None
    destinations: tuple[NodeId, ...] = ()
    issues: tuple[DeadLetterRoutingIssue, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.queue, QueueNode) or not isinstance(self.status, DeadLetterCoverageStatus):
            raise TopologyValidationError("DeadLetterCoverage requires a QueueNode and DeadLetterCoverageStatus")
        if self.routing_key is not None and not isinstance(self.routing_key, str):
            raise TopologyValidationError("DeadLetterCoverage.routing_key must be str or None")
        if self.dead_letter_exchange is not None and (
            not isinstance(self.dead_letter_exchange, NodeId) or self.dead_letter_exchange.kind != NodeKind.EXCHANGE
        ):
            raise TopologyValidationError("DeadLetterCoverage.dead_letter_exchange must be an exchange NodeId or None")
        if not isinstance(self.destinations, tuple) or any(
            not isinstance(node, NodeId) or node.kind != NodeKind.QUEUE for node in self.destinations
        ):
            raise TopologyValidationError("DeadLetterCoverage.destinations must be a tuple of queue NodeId values")
        if not isinstance(self.issues, tuple) or any(
            not isinstance(issue, DeadLetterRoutingIssue) for issue in self.issues
        ):
            raise TopologyValidationError("DeadLetterCoverage.issues must be a tuple of DeadLetterRoutingIssue values")
        references = (*self.destinations, *(issue.resource for issue in self.issues))
        if self.dead_letter_exchange is not None:
            references += (self.dead_letter_exchange,)
        if any((node.cluster_id, node.vhost) != (self.queue.id.cluster_id, self.queue.id.vhost) for node in references):
            raise TopologyValidationError("DeadLetterCoverage resources must share the queue cluster and vhost")
        self._validate_status()
        object.__setattr__(self, "destinations", tuple(sorted(set(self.destinations), key=node_sort_key)))
        object.__setattr__(
            self,
            "issues",
            tuple(sorted(set(self.issues), key=lambda issue: (node_sort_key(issue.resource), issue.reason.value))),
        )

    def _validate_status(self) -> None:
        if (self.status == DeadLetterCoverageStatus.DESTINATION_POSSIBLE) != bool(self.destinations):
            raise TopologyValidationError("DeadLetterCoverage destinations require destination_possible status")
        if (
            self.status
            in {
                DeadLetterCoverageStatus.MISSING_EXCHANGE,
                DeadLetterCoverageStatus.NO_DESTINATION,
                DeadLetterCoverageStatus.DESTINATION_POSSIBLE,
            }
            and self.dead_letter_exchange is None
        ):
            raise TopologyValidationError("DeadLetterCoverage status requires a configured exchange")
        if self.status == DeadLetterCoverageStatus.NO_DLX and (
            self.dead_letter_exchange is not None or self.routing_key is not None or self.issues
        ):
            raise TopologyValidationError("DeadLetterCoverage no_dlx cannot contain routing settings or issues")
        if self.status == DeadLetterCoverageStatus.UNDETERMINED and not self.issues:
            raise TopologyValidationError("DeadLetterCoverage undetermined requires routing issues")
        if (self.status == DeadLetterCoverageStatus.NOT_APPLICABLE) != (self.queue.queue_type == "stream"):
            raise TopologyValidationError("DeadLetterCoverage not_applicable is reserved for streams")


@dataclass(frozen=True, slots=True)
class _DeadLetterSettings:
    exchange: NodeId | None = None
    routing_key: str | None = None
    uncertainty: DeadLetterUncertainty | None = None


def _dead_letter_edges(topology: ClusterTopology) -> dict[NodeId, list[TopologyEdge]]:
    by_queue: dict[NodeId, list[TopologyEdge]] = {}
    for edge in topology.edges:
        if edge.kind == EdgeKind.DEAD_LETTER:
            by_queue.setdefault(edge.source, []).append(edge)
    return by_queue


def _captured_exchange_ids(topology: ClusterTopology) -> set[NodeId]:
    return {exchange.id for exchange in topology.exchanges} | {
        row.resource for row in topology.policy_inventory.selections if row.resource.kind is NodeKind.EXCHANGE
    }


def _retained_dead_letter_exchange(queue: QueueNode) -> ConfigurationValue[str] | None:
    if queue.quorum_delivery is not None:
        return queue.quorum_delivery.dead_letter_exchange
    return queue.classic_dead_letter_exchange


def _dead_letter_exchange_argument_is_null(retained: ConfigurationValue[str] | None) -> bool:
    return (
        retained is not None
        and ConfigurationUncertainty.CAPTURED_NULL in retained.uncertainties
        and any(
            item.source in {ConfigurationSource.QUEUE_ARGUMENT, ConfigurationSource.OBSERVED_QUEUE_ARGUMENT}
            and item.key == "x-dead-letter-exchange"
            and item.value is None
            for item in retained.evidence
        )
    )


def _dead_letter_exchange_conflicts(retained: ConfigurationValue[str] | None, name: str | None) -> bool:
    return retained is not None and (
        ConfigurationUncertainty.CONFLICTING_EVIDENCE in retained.uncertainties
        or (
            name is not None
            and retained.status in {ConfigurationStatus.KNOWN, ConfigurationStatus.UNSET}
            and retained.value != name
        )
    )


def _dead_letter_settings(queue: QueueNode, edges: Sequence[TopologyEdge]) -> _DeadLetterSettings:
    """Read normalized exchange and routing key evidence before traversal."""
    edge = edges[0] if len(edges) == 1 else None
    exchange = edge.target if edge else None
    routing_key = edge.routing_key if edge and not queue.dead_letter_routing_key_conflict else None
    if queue.queue_type not in {"classic", "quorum"}:
        uncertainty = None if queue.queue_type == "stream" else DeadLetterUncertainty.UNSUPPORTED_QUEUE_TYPE
        return _DeadLetterSettings(exchange, routing_key, uncertainty)
    retained = _retained_dead_letter_exchange(queue)
    if _dead_letter_exchange_argument_is_null(retained):
        return _DeadLetterSettings(uncertainty=DeadLetterUncertainty.DLX_ROUTE_NOT_CAPTURED)
    name = exchange.name if exchange is not None else queue.unresolved_dead_letter_exchange
    if len(edges) > 1 or _dead_letter_exchange_conflicts(retained, name):
        return _DeadLetterSettings(uncertainty=DeadLetterUncertainty.CONFLICTING_ROUTES)
    if exchange is not None:
        return _DeadLetterSettings(exchange, routing_key)

    exchange_evidence = retained is not None and retained.status in {
        ConfigurationStatus.KNOWN,
        ConfigurationStatus.UNKNOWN,
    }
    if not queue.dead_letter_route_unknown and not exchange_evidence:
        return _DeadLetterSettings()

    if name is None and retained is not None:
        name = retained.value
    exchange = NodeId(queue.id.vhost, name, NodeKind.EXCHANGE, queue.id.cluster_id) if name is not None else None
    return _DeadLetterSettings(exchange, uncertainty=DeadLetterUncertainty.DLX_ROUTE_NOT_CAPTURED)


def _effective_dead_letter_exchange(queue: QueueNode, edges: Sequence[TopologyEdge]) -> ConfigurationValue[str]:
    """Resolve the configured exchange identity and uncertainty without tracing routes."""
    if queue.queue_type == "stream":
        return ConfigurationValue(status=ConfigurationStatus.NOT_APPLICABLE, uncertainties=())

    # The exchange can be known even when its routing key is ambiguous.
    if len(edges) > 1 and len({edge.target for edge in edges}) == 1:
        edges = edges[:1]
    settings = _dead_letter_settings(queue, edges)
    if settings.uncertainty is DeadLetterUncertainty.UNSUPPORTED_QUEUE_TYPE:
        return ConfigurationValue(uncertainties=(ConfigurationUncertainty.UNSUPPORTED_QUEUE_TYPE,))

    retained = _retained_dead_letter_exchange(queue)
    if settings.uncertainty is DeadLetterUncertainty.CONFLICTING_ROUTES:
        return ConfigurationValue(
            evidence=retained.evidence if retained is not None else (),
            uncertainties=(ConfigurationUncertainty.CONFLICTING_EVIDENCE,),
        )
    name = settings.exchange.name if settings.exchange is not None else None
    if name is not None:
        evidence = (
            retained.evidence
            if retained is not None and retained.value == name
            else (ConfigurationEvidence(ConfigurationSource.DERIVED, "dead_letter_exchange", name),)
        )
        return ConfigurationValue(name, ConfigurationStatus.KNOWN, evidence, ())
    if retained is not None and (settings.uncertainty is None or retained.status is ConfigurationStatus.UNKNOWN):
        return retained
    return ConfigurationValue()


def _comparable_dead_letter_exchange(
    queue: QueueNode, edges: Sequence[TopologyEdge], captured_exchanges: Collection[NodeId]
) -> ConfigurationValue[str]:
    setting = _effective_dead_letter_exchange(queue, edges)
    name = setting.value
    literal_name = (
        name is not None and NodeId(queue.id.vhost, name, NodeKind.EXCHANGE, queue.id.cluster_id) in captured_exchanges
    )
    return cast("ConfigurationValue[str]", _comparable_setting(setting, literal_name=literal_name))


class _DeadLetterRouter:
    """Resolve queue-specific settings and delegate exchange traversal."""

    def __init__(self, topology: ClusterTopology) -> None:
        self.router = _ExchangeRouter(topology)
        self.dead_letters = _dead_letter_edges(topology)

    def coverage(self, queue: QueueNode) -> DeadLetterCoverage:
        settings = _dead_letter_settings(queue, self.dead_letters.get(queue.id, ()))
        exchange, routing_key = settings.exchange, settings.routing_key
        if queue.queue_type == "stream":
            return DeadLetterCoverage(queue, DeadLetterCoverageStatus.NOT_APPLICABLE, exchange, routing_key)
        if settings.uncertainty is not None:
            return DeadLetterCoverage(
                queue,
                DeadLetterCoverageStatus.UNDETERMINED,
                exchange,
                routing_key,
                issues=(DeadLetterRoutingIssue(queue.id, settings.uncertainty),),
            )
        if exchange is None:
            return DeadLetterCoverage(queue, DeadLetterCoverageStatus.NO_DLX)
        key_issues = (
            (DeadLetterRoutingIssue(queue.id, DeadLetterUncertainty.CONFLICTING_ROUTES),)
            if queue.dead_letter_routing_key_conflict
            else ()
        )
        if exchange not in self.router.exchanges:
            return DeadLetterCoverage(
                queue, DeadLetterCoverageStatus.MISSING_EXCHANGE, exchange, routing_key, issues=key_issues
            )
        evidence = self.router.trace(exchange, routing_key)
        issues = key_issues + tuple(
            DeadLetterRoutingIssue(issue.resource, DeadLetterUncertainty(issue.reason.value))
            for issue in evidence.issues
            if not (
                queue.dead_letter_routing_key_conflict and issue.reason is RoutingUncertainty.ROUTING_KEY_NOT_CAPTURED
            )
        )
        return DeadLetterCoverage(
            queue,
            DeadLetterCoverageStatus(evidence.status.value),
            exchange,
            routing_key,
            tuple(evidence.destinations),
            issues,
        )


def dead_letter_coverage(topology: ClusterTopology) -> tuple[DeadLetterCoverage, ...]:
    """Return a canonically ordered result for every contained queue.

    Effective arguments and selected regular-policy values are already resolved
    into dead-letter edges. Follow bindings and conditional alternate exchanges
    within the same routing operation; stop at queues. Retain captured DLX evidence
    where a graph edge is unavailable. Ignore later dead-letter and shovel
    operations, message history, runtime health, and delivery safety.
    """
    router = _DeadLetterRouter(topology)
    return tuple(router.coverage(queue) for queue in sorted(topology.queues, key=lambda queue: node_sort_key(queue.id)))
