"""Find literal topic bindings covered by a wildcard at the same endpoints."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rabbitmq_management_sdk.topology.models import EdgeKind
from rabbitmq_management_sdk.topology.ordering import edge_sort_key
from rabbitmq_management_sdk.topology.routing import _topic_matches

if TYPE_CHECKING:
    from rabbitmq_management_sdk.topology.models import ClusterTopology, NodeId, TopologyEdge


@dataclass(frozen=True, slots=True)
class RedundantTopicBinding:
    """One captured literal binding and the wildcard binding that covers it."""

    literal_binding: TopologyEdge
    wildcard_binding: TopologyEdge


def redundant_topic_bindings(topology: ClusterTopology) -> tuple[RedundantTopicBinding, ...]:
    """Return one finding per matching pair with captured empty arguments."""
    topic_sources = {
        exchange.id for exchange in topology.exchanges if exchange.exchange_type == "topic" and not exchange.is_default
    }
    literals: dict[tuple[NodeId, NodeId], list[tuple[str, TopologyEdge]]] = defaultdict(list)
    wildcards: dict[tuple[NodeId, NodeId], list[tuple[str, TopologyEdge]]] = defaultdict(list)
    for edge in topology.edges:
        key = edge.routing_key
        if (
            edge.kind == EdgeKind.BINDING
            and edge.source in topic_sources
            and edge.arguments_captured
            and edge.arguments is None
            and key is not None
        ):
            groups = wildcards if {"*", "#"}.intersection(key.split(".")) else literals
            groups[edge.source, edge.target].append((key, edge))

    findings = (
        RedundantTopicBinding(literal, wildcard)
        for endpoints, bindings in literals.items()
        for key, literal in bindings
        for pattern, wildcard in wildcards.get(endpoints, ())
        if _topic_matches(pattern, key)
    )
    return tuple(
        sorted(
            findings,
            key=lambda finding: (edge_sort_key(finding.literal_binding), edge_sort_key(finding.wildcard_binding)),
        )
    )
