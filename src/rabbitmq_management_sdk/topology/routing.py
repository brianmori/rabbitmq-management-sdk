"""Shared exchange routing mechanics and immutable uncertainty values.

Consumers import the value types from the topology facade. Routing mechanics
are implementation details shared by exchange and dead-letter coverage.
"""

from __future__ import annotations

import json
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property
from typing import TYPE_CHECKING

from rabbitmq_management_sdk.exceptions import TopologyValidationError
from rabbitmq_management_sdk.topology.models import EdgeKind, NodeId, NodeKind
from rabbitmq_management_sdk.topology.ordering import edge_sort_key

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import JsonValue

    from rabbitmq_management_sdk.topology.models import ClusterTopology, ExchangeNode, TopologyEdge


class RoutingStatus(StrEnum):
    """Destination evidence for the supplied routing-key context."""

    NO_DESTINATION = "no_destination"
    DESTINATION_POSSIBLE = "destination_possible"
    UNDETERMINED = "undetermined"


class RoutingUncertainty(StrEnum):
    """Reasons a captured exchange routing decision remains unresolved."""

    ROUTING_KEY_NOT_CAPTURED = "routing_key_not_captured"
    MESSAGE_HEADERS_NOT_CAPTURED = "message_headers_not_captured"
    UNSUPPORTED_ROUTING_SEMANTICS = "unsupported_routing_semantics"
    MISSING_RESOURCE = "missing_resource"
    BINDINGS_NOT_CAPTURED = "bindings_not_captured"
    QUEUES_NOT_CAPTURED = "queues_not_captured"
    INCOMPLETE_BINDING = "incomplete_binding"
    CONFLICTING_ROUTES = "conflicting_routes"
    CONFLICTING_EXCHANGE_TYPES = "conflicting_exchange_types"
    POLICY_SELECTION_NOT_CAPTURED = "policy_selection_not_captured"
    EXCHANGE_ARGUMENTS_NOT_CAPTURED = "exchange_arguments_not_captured"


@dataclass(frozen=True, slots=True)
class RoutingIssue:
    """An unresolved routing decision and its complete resource identity."""

    resource: NodeId
    reason: RoutingUncertainty

    def __post_init__(self) -> None:
        if not isinstance(self.resource, NodeId):
            raise TopologyValidationError("RoutingIssue.resource must be NodeId")
        if not isinstance(self.reason, RoutingUncertainty):
            raise TopologyValidationError("RoutingIssue.reason must be RoutingUncertainty")


@dataclass(slots=True)
class _RoutingEvidence:
    destinations: set[NodeId] = field(default_factory=set)
    conditional_destinations: set[NodeId] = field(default_factory=set)
    issues: set[RoutingIssue] = field(default_factory=set)
    open_branch: bool = False

    @property
    def status(self) -> RoutingStatus:
        if self.destinations:
            return RoutingStatus.DESTINATION_POSSIBLE
        if self.conditional_destinations or self.open_branch:
            return RoutingStatus.UNDETERMINED
        return RoutingStatus.NO_DESTINATION


class _ExchangeRouter:
    """Index one immutable graph and evaluate exchange routing contexts."""

    def __init__(
        self,
        topology: ClusterTopology,
        *,
        incomplete_binding_arguments: frozenset[TopologyEdge] = frozenset(),
        publication_vhosts: frozenset[str] | None = None,
        opaque_arguments: Callable[[JsonValue], bool] | None = None,
    ) -> None:
        self.topology = topology
        self.incomplete_binding_arguments = incomplete_binding_arguments
        self.publication_vhosts = publication_vhosts
        self.opaque_arguments = opaque_arguments
        self.bindings: dict[NodeId, list[TopologyEdge]] = {}
        self.alternates: dict[NodeId, list[TopologyEdge]] = {}
        for edge in sorted(topology.edges, key=edge_sort_key):
            if edge.kind == EdgeKind.BINDING:
                self.bindings.setdefault(edge.source, []).append(edge)
            elif edge.kind == EdgeKind.ALTERNATE_EXCHANGE:
                self.alternates.setdefault(edge.source, []).append(edge)
        self.exchanges = {exchange.id: exchange for exchange in topology.exchanges}
        self._evidence_cache: dict[tuple[NodeId, str | None], _RoutingEvidence] = {}

    @cached_property
    def _queues_by_vhost(self) -> dict[str, list[NodeId]]:
        queues: dict[str, list[NodeId]] = defaultdict(list)
        for queue in self.topology.queues:
            queue_id = queue.id
            queues[queue_id.vhost].append(queue_id)
        return queues

    @cached_property
    def _observed_only_queues_by_vhost(self) -> dict[str, set[NodeId]]:
        queues: dict[str, set[NodeId]] = defaultdict(set)
        for queue_id, _ in self.topology.policy_inventory._observed_only_queue_types:
            queues[queue_id.vhost].add(queue_id)
        return queues

    @cached_property
    def _observed_exchange_types(self) -> dict[NodeId, set[str]]:
        types: dict[NodeId, set[str]] = defaultdict(set)
        for identity, exchange_type, _ in self.topology.observed_exchange_attributes:
            types[identity].add(exchange_type)
        return types

    @cached_property
    def _observed_only_alternate_gaps(self) -> dict[NodeId, tuple[bool, bool]]:
        return {
            identity: (policy_unknown, arguments_unknown)
            for identity, policy_unknown, arguments_unknown in self.topology.observed_only_exchange_alternate_gaps
        }

    def _is_observed_exchange(self, node: NodeId) -> bool:
        return (
            self.publication_vhosts is not None
            and node.kind == NodeKind.EXCHANGE
            and node.vhost in self.publication_vhosts
            and node in self._observed_exchange_types
        )

    def trace(self, origin: NodeId, routing_key: str | None) -> _RoutingEvidence:
        cache_key = (origin, routing_key)
        if cache_key not in self._evidence_cache:
            self._evidence_cache[cache_key] = self._trace(origin, routing_key)
        return self._evidence_cache[cache_key]

    def _trace(self, origin: NodeId, routing_key: str | None) -> _RoutingEvidence:
        evidence = _RoutingEvidence()
        pending = deque([(origin, True)])
        visited: set[tuple[NodeId, bool]] = set()
        implicit_default = (
            origin
            if origin.name == "" and self.publication_vhosts is not None and origin.vhost in self.publication_vhosts
            else None
        )
        while pending:
            node, established = pending.popleft()
            if (node, established) in visited:
                continue
            visited.add((node, established))
            if (
                node != implicit_default
                and node not in self.topology.all_node_ids
                and not self._is_observed_exchange(node)
            ):
                evidence.issues.add(RoutingIssue(node, RoutingUncertainty.MISSING_RESOURCE))
                evidence.open_branch = True
            elif node.kind == NodeKind.QUEUE:
                targets = evidence.destinations if established else evidence.conditional_destinations
                targets.add(node)
            elif node.name == "":
                self._default_destinations(node, origin, routing_key, established, evidence)
            else:
                pending.extend(self._exchange_routes(node, routing_key, established, evidence))
        return evidence

    def _default_destinations(
        self, node: NodeId, origin: NodeId, routing_key: str | None, established: bool, evidence: _RoutingEvidence
    ) -> None:
        if node != origin:
            evidence.issues.add(RoutingIssue(node, RoutingUncertainty.UNSUPPORTED_ROUTING_SEMANTICS))
            evidence.open_branch = True
            return
        if routing_key is None:
            queues = self._queues_by_vhost.get(node.vhost)
            if queues:
                evidence.issues.add(RoutingIssue(node, RoutingUncertainty.ROUTING_KEY_NOT_CAPTURED))
                evidence.conditional_destinations.update(queues)
            self._default_queue_gap(node, evidence)
        elif established:
            target = NodeId(node.vhost, routing_key, NodeKind.QUEUE, node.cluster_id)
            queue = self.topology.nodes_by_id.get(target)
            if queue is not None:
                evidence.destinations.add(queue.id)
            else:
                self._default_queue_gap(target, evidence)

    def _default_queue_gap(self, resource: NodeId, evidence: _RoutingEvidence) -> None:
        if self.publication_vhosts is None:
            return
        if not self.topology.queues_captured:
            reason = RoutingUncertainty.QUEUES_NOT_CAPTURED
        else:
            observed = self._observed_only_queues_by_vhost.get(resource.vhost)
            if not observed or (resource.kind == NodeKind.QUEUE and resource not in observed):
                return
            reason = RoutingUncertainty.MISSING_RESOURCE
        evidence.issues.add(RoutingIssue(resource, reason))
        evidence.open_branch = True

    def _exchange_type(self, node: NodeId, exchange: ExchangeNode | None) -> str | None:
        if self.publication_vhosts is None:
            assert exchange is not None
            return exchange.exchange_type
        observed = self._observed_exchange_types.get(node, set())
        if exchange is not None and (not observed or node not in self.topology.supplemented_exchange_ids):
            observed = observed | {exchange.exchange_type}
        return next(iter(observed)) if len(observed) == 1 else None

    def _exchange_routes(
        self, node: NodeId, routing_key: str | None, established: bool, evidence: _RoutingEvidence
    ) -> list[tuple[NodeId, bool]]:
        exchange = self.exchanges.get(node)
        exchange_type = self._exchange_type(node, exchange)
        bindings_captured = self.topology.bindings_captured
        if not bindings_captured:
            evidence.issues.add(RoutingIssue(node, RoutingUncertainty.BINDINGS_NOT_CAPTURED))
            evidence.open_branch = True
        if exchange_type is None:
            evidence.issues.add(RoutingIssue(node, RoutingUncertainty.CONFLICTING_EXCHANGE_TYPES))
            evidence.open_branch = True
            return []
        if exchange_type not in {"direct", "topic", "fanout", "headers"}:
            evidence.issues.add(RoutingIssue(node, RoutingUncertainty.UNSUPPORTED_ROUTING_SEMANTICS))
            evidence.open_branch = True
            return [(alternate.target, False) for alternate in self.alternates.get(node, ())]
        matches = [
            (
                edge,
                *_binding_matches(
                    exchange_type,
                    edge,
                    routing_key,
                    arguments_available=edge not in self.incomplete_binding_arguments,
                    opaque_arguments=self.opaque_arguments,
                ),
            )
            for edge in self.bindings.get(node, ())
        ]
        routes = []
        for edge, matches_binding, reason in matches:
            if reason is not None:
                evidence.issues.add(RoutingIssue(node, reason))
            if matches_binding is not False:
                routes.append((edge.target, established and matches_binding is True))
        alternates = self.alternates.get(node, ())
        policy_unknown, arguments_unknown = (
            (exchange.alternate_exchange_policy_unknown, exchange.alternate_exchange_arguments_unknown)
            if exchange is not None
            else self._observed_only_alternate_gaps.get(node, (True, True))
        )
        if (not alternates and not policy_unknown and not arguments_unknown) or any(
            match is True for _, match, _ in matches
        ):
            return routes
        if policy_unknown:
            evidence.issues.add(RoutingIssue(node, RoutingUncertainty.POLICY_SELECTION_NOT_CAPTURED))
            evidence.open_branch = True
        if arguments_unknown:
            evidence.issues.add(RoutingIssue(node, RoutingUncertainty.EXCHANGE_ARGUMENTS_NOT_CAPTURED))
            evidence.open_branch = True
        if alternates:
            if len(alternates) > 1:
                evidence.issues.add(RoutingIssue(node, RoutingUncertainty.CONFLICTING_ROUTES))
                evidence.open_branch = True
            definite = (
                established
                and bindings_captured
                and not arguments_unknown
                and len(alternates) == 1
                and all(match is False for _, match, _ in matches)
            )
            routes.extend((alternate.target, definite) for alternate in alternates)
        return routes


def _binding_matches(
    exchange_type: str,
    edge: TopologyEdge,
    routing_key: str | None,
    *,
    arguments_available: bool = True,
    opaque_arguments: Callable[[JsonValue], bool] | None = None,
) -> tuple[bool | None, RoutingUncertainty | None]:
    if exchange_type == "fanout":
        return True, None
    if exchange_type == "headers":
        has_arguments = arguments_available and (edge.arguments is not None or edge.arguments_captured)
        return (
            _headers_match(edge.arguments, opaque_arguments=opaque_arguments)
            if has_arguments
            else (None, RoutingUncertainty.INCOMPLETE_BINDING)
        )
    if edge.routing_key is None:
        return None, RoutingUncertainty.INCOMPLETE_BINDING
    if routing_key is None:
        universal = exchange_type == "topic" and edge.routing_key and set(edge.routing_key.split(".")) == {"#"}
        return (True, None) if universal else (None, RoutingUncertainty.ROUTING_KEY_NOT_CAPTURED)
    if exchange_type == "direct":
        return routing_key == edge.routing_key, None
    return _topic_matches(edge.routing_key, routing_key), None


def _headers_match(
    arguments: str | None, *, opaque_arguments: Callable[[JsonValue], bool] | None = None
) -> tuple[bool | None, RoutingUncertainty | None]:
    try:
        values = json.loads(arguments) if arguments is not None else {}
    except (ValueError, RecursionError):
        return None, RoutingUncertainty.INCOMPLETE_BINDING
    if not isinstance(values, dict) or (opaque_arguments is not None and opaque_arguments(values)):
        return None, RoutingUncertainty.INCOMPLETE_BINDING
    mode = values.get("x-match", "all")
    if mode not in ("all", "any", "all-with-x", "any-with-x"):
        return None, RoutingUncertainty.INCOMPLETE_BINDING
    keys = [key for key in values if key != "x-match" and (mode.endswith("with-x") or not key.startswith("x-"))]
    if not keys:
        return mode in ("all", "all-with-x"), None
    return None, RoutingUncertainty.MESSAGE_HEADERS_NOT_CAPTURED


def _topic_matches(pattern: str, routing_key: str) -> bool:
    """Match RabbitMQ topic words iteratively, with no regex approximation."""
    words = routing_key.split(".") if routing_key else []
    tokens = pattern.split(".") if pattern else []
    pending = [(0, 0)]
    seen = set()
    while pending:
        token, word = pending.pop()
        if (token, word) in seen:
            continue
        seen.add((token, word))
        if token == len(tokens):
            if word == len(words):
                return True
        elif tokens[token] == "#":
            pending.append((token + 1, word))
            if word < len(words):
                pending.append((token, word + 1))
        elif word < len(words) and tokens[token] in ("*", words[word]):
            pending.append((token + 1, word + 1))
    return False
