"""Report binding durability and version-specific declaration restrictions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from rabbitmq_management_sdk.exceptions import TopologyAnalysisError, TopologyValidationError
from rabbitmq_management_sdk.topology.models import EdgeKind, ExchangeNode, NodeId, NodeKind, QueueNode, TopologyEdge
from rabbitmq_management_sdk.topology.ordering import edge_sort_key, node_sort_key

if TYPE_CHECKING:
    from typing import Literal

    from rabbitmq_management_sdk.topology.models import ClusterTopology

_DEFAULT_TOPIC_BINDING_TARGET = "4.4.2"
# Exact stable tags checked in rabbit_exchange_type_topic.erl.
_TOPIC_HASH_LIMITS: dict[str, int | None] = {
    "4.2.9": None,
    **dict.fromkeys((f"4.3.{patch}" for patch in range(5)), None),
    **dict.fromkeys((f"4.3.{patch}" for patch in range(5, 10)), 2),
    **dict.fromkeys(("4.4.0", "4.4.1", "4.4.2"), 2),
}


class BindingDurabilityKind(StrEnum):
    """Endpoint durability categories in the versioned exchange guides."""

    FULLY_DURABLE = "fully_durable"
    SEMI_DURABLE = "semi_durable"
    FULLY_TRANSIENT = "fully_transient"
    UNCLASSIFIED = "unclassified"
    UNKNOWN = "unknown"


_BINDING_KINDS = {
    (True, True): BindingDurabilityKind.FULLY_DURABLE,
    (True, False): BindingDurabilityKind.SEMI_DURABLE,
    (False, False): BindingDurabilityKind.FULLY_TRANSIENT,
    (False, True): BindingDurabilityKind.UNCLASSIFIED,
}


@dataclass(frozen=True, slots=True)
class BindingDurability:
    """A captured binding and the durability of each endpoint, when known."""

    binding: TopologyEdge
    source_durable: bool | None
    target_durable: bool | None

    def __post_init__(self) -> None:
        """Validate the captured edge kind and tri-state endpoint flags."""
        if not isinstance(self.binding, TopologyEdge) or self.binding.kind != EdgeKind.BINDING:
            raise TopologyValidationError("BindingDurability.binding must be a binding TopologyEdge")
        if any(
            value is not None and not isinstance(value, bool) for value in (self.source_durable, self.target_durable)
        ):
            raise TopologyValidationError("BindingDurability endpoint durability must be bool or None")

    @property
    def source(self) -> NodeId:
        """Return the binding's source exchange identity."""
        return self.binding.source

    @property
    def target(self) -> NodeId:
        """Return the complete queue or exchange target identity."""
        return self.binding.target

    @property
    def classification(self) -> BindingDurabilityKind:
        """Classify known endpoint combinations using the exchange guides."""
        if self.source_durable is None or self.target_durable is None:
            return BindingDurabilityKind.UNKNOWN
        return _BINDING_KINDS[self.source_durable, self.target_durable]


class QueueDeclarationStatus(StrEnum):
    """Outcome under the specific RabbitMQ 4.3 default restriction."""

    REJECTED_BY_DEFAULT = "rejected_by_default"
    NOT_AFFECTED = "not_affected"
    INDETERMINATE = "indeterminate"


@dataclass(frozen=True, slots=True)
class QueueDeclarationCompatibility:
    """Re-declaration evidence for one captured non-durable classic queue.

    The target assumes ``deprecated_features.permit.transient_nonexcl_queues``
    is false. The outcome describes this restriction alone.
    """

    queue: NodeId
    exclusive: bool | None
    target_version: Literal["4.3"] = field(default="4.3", init=False)
    assumes_default_settings: Literal[True] = field(default=True, init=False)

    def __post_init__(self) -> None:
        """Validate queue identity and optional exclusivity evidence."""
        if not isinstance(self.queue, NodeId) or self.queue.kind != NodeKind.QUEUE:
            raise TopologyValidationError("QueueDeclarationCompatibility.queue must be a queue NodeId")
        if self.exclusive is not None and not isinstance(self.exclusive, bool):
            raise TopologyValidationError("QueueDeclarationCompatibility.exclusive must be bool or None")

    @property
    def status(self) -> QueueDeclarationStatus:
        """Return the outcome of the transient non-exclusive declaration rule."""
        if self.exclusive is None:
            return QueueDeclarationStatus.INDETERMINATE
        return QueueDeclarationStatus.NOT_AFFECTED if self.exclusive else QueueDeclarationStatus.REJECTED_BY_DEFAULT


class TopicBindingCompatibilityStatus(StrEnum):
    """Outcome of checking the target's standalone hash-wildcard rule."""

    WITHIN_LIMIT = "within_limit"
    EXCEEDS_LIMIT = "exceeds_limit"
    SOURCE_TYPE_UNKNOWN = "source_type_unknown"
    ROUTING_KEY_NOT_CAPTURED = "routing_key_not_captured"
    TARGET_UNVERIFIED = "target_unverified"


@dataclass(frozen=True, slots=True)
class TopicBindingCompatibility:
    """Redeclaration evidence for one captured topic or unresolved-source binding."""

    binding: TopologyEdge
    target_version: str
    topic_source_confirmed: bool

    def __post_init__(self) -> None:
        """Validate the binding and scope evidence."""
        if not isinstance(self.binding, TopologyEdge) or self.binding.kind != EdgeKind.BINDING:
            raise TopologyValidationError("TopicBindingCompatibility.binding must be a binding TopologyEdge")
        if not isinstance(self.target_version, str) or not self.target_version.strip():
            raise TopologyValidationError("TopicBindingCompatibility.target_version must be a nonempty string")
        if not isinstance(self.topic_source_confirmed, bool):
            raise TopologyValidationError("TopicBindingCompatibility.topic_source_confirmed must be bool")

    @property
    def routing_key(self) -> str | None:
        """Return the original captured key, including an explicit empty key."""
        return self.binding.routing_key

    @property
    def hash_wildcard_count(self) -> int | None:
        """Count words equal to ``#`` without normalizing the binding key."""
        key = self.routing_key
        return None if key is None else key.split(".").count("#")

    @property
    def limit(self) -> int | None:
        """Return the applicable cap, when the target and topic source establish one."""
        return _TOPIC_HASH_LIMITS.get(self.target_version) if self.topic_source_confirmed else None

    @property
    def status(self) -> TopicBindingCompatibilityStatus:
        """Return the outcome of this rule using the available evidence."""
        if not self.topic_source_confirmed:
            return TopicBindingCompatibilityStatus.SOURCE_TYPE_UNKNOWN
        if (count := self.hash_wildcard_count) is None:
            return TopicBindingCompatibilityStatus.ROUTING_KEY_NOT_CAPTURED
        if self.target_version not in _TOPIC_HASH_LIMITS:
            return TopicBindingCompatibilityStatus.TARGET_UNVERIFIED
        if (limit := self.limit) is not None and count > limit:
            return TopicBindingCompatibilityStatus.EXCEEDS_LIMIT
        return TopicBindingCompatibilityStatus.WITHIN_LIMIT


@dataclass(frozen=True, slots=True)
class TopicBindingCompatibilityReport:
    """Target rule, source version evidence, and canonically ordered binding results."""

    target_version: str = _DEFAULT_TOPIC_BINDING_TARGET
    captured_broker_versions: tuple[str, ...] = ()
    bindings: tuple[TopicBindingCompatibility, ...] = ()
    bindings_captured: bool = False

    @property
    def target_verified(self) -> bool:
        """Return whether the audit has a rule for this exact target release."""
        return self.target_version in _TOPIC_HASH_LIMITS

    @property
    def limit(self) -> int | None:
        """Return the target's cap, if known and present."""
        return _TOPIC_HASH_LIMITS.get(self.target_version)

    @property
    def incompatible_bindings(self) -> tuple[TopicBindingCompatibility, ...]:
        """Return bindings that exceed the verified target limit."""
        return tuple(row for row in self.bindings if row.status is TopicBindingCompatibilityStatus.EXCEEDS_LIMIT)

    @property
    def indeterminate_bindings(self) -> tuple[TopicBindingCompatibility, ...]:
        """Return bindings with insufficient source, key, or target evidence."""
        determined = {TopicBindingCompatibilityStatus.EXCEEDS_LIMIT, TopicBindingCompatibilityStatus.WITHIN_LIMIT}
        return tuple(row for row in self.bindings if row.status not in determined)


def binding_durability(topology: ClusterTopology) -> tuple[BindingDurability, ...]:
    """Describe every captured binding, including parallel and dangling edges."""
    results = []
    bindings = (edge for edge in topology.edges if edge.kind == EdgeKind.BINDING)
    for edge in sorted(bindings, key=edge_sort_key):
        source = topology.nodes_by_id.get(edge.source)
        target = topology.nodes_by_id.get(edge.target)
        results.append(
            BindingDurability(
                edge,
                source.durable if isinstance(source, ExchangeNode) else None,
                target.durable if isinstance(target, (ExchangeNode, QueueNode)) else None,
            )
        )
    return tuple(results)


def queue_declaration_compatibility(topology: ClusterTopology) -> tuple[QueueDeclarationCompatibility, ...]:
    """Assess contained non-durable classic queues against RabbitMQ 4.3 defaults."""
    # Revisit deprecation when the SDK drops support for RabbitMQ 4.2 captures.
    # Captures from 4.3 brokers that allow transient non-exclusive queues can
    # still be checked against the 4.3 default.
    candidates = (queue for queue in topology.queues if queue.queue_type == "classic" and not queue.durable)
    return tuple(
        QueueDeclarationCompatibility(queue.id, queue.exclusive)
        for queue in sorted(candidates, key=lambda queue: node_sort_key(queue.id))
    )


def topic_binding_compatibility(
    topology: ClusterTopology, *, target_version: str = _DEFAULT_TOPIC_BINDING_TARGET
) -> TopicBindingCompatibilityReport:
    """Assess captured bindings against the independently chosen target rule."""
    if not isinstance(target_version, str) or not target_version.strip():
        raise TopologyAnalysisError("target_version must be a nonempty RabbitMQ version string")

    conflicting_sources = {
        identity
        for identity, exchange_type, _ in topology.observed_exchange_attributes
        if isinstance(node := topology.nodes_by_id.get(identity), ExchangeNode) and node.exchange_type != exchange_type
    }
    findings = []
    for edge in sorted((edge for edge in topology.edges if edge.kind == EdgeKind.BINDING), key=edge_sort_key):
        source = topology.nodes_by_id.get(edge.source)
        if isinstance(source, ExchangeNode) and source.is_default:
            continue
        source_type = (
            source.exchange_type if isinstance(source, ExchangeNode) and source.id not in conflicting_sources else None
        )
        if not source_type or source_type == "topic":
            findings.append(TopicBindingCompatibility(edge, target_version, source_type == "topic"))
    return TopicBindingCompatibilityReport(
        target_version=target_version,
        captured_broker_versions=topology.captured_broker_versions,
        bindings=tuple(findings),
        bindings_captured=topology.bindings_captured,
    )
