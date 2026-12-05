"""Inventory captured policy selections and compare declaration scopes."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import combinations
from typing import TYPE_CHECKING

from pydantic import ValidationError

from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import QueueType
from rabbitmq_management_sdk.resources.v4.policies.schemas.common import PolicyApplyTo
from rabbitmq_management_sdk.topology.models import (
    NodeId,
    NodeKind,
    PolicyCoverage,
    PolicyDeclaration,
    PolicyId,
    PolicyInventory,
    PolicyKind,
    PolicySelection,
    PolicySelectionStatus,
)
from rabbitmq_management_sdk.topology.ordering import node_sort_key, optional_string_sort_key
from rabbitmq_management_sdk.topology.policy_routes import _apply_to_matches

if TYPE_CHECKING:
    from collections.abc import Collection

    from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
    from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
    from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse
    from rabbitmq_management_sdk.topology.models import ClusterTopology, ExchangeNode, QueueNode


_SELECTION_FIELDS = ((PolicyKind.REGULAR, "policy"), (PolicyKind.OPERATOR, "operator_policy"))
_POLICY_TARGETS = ((NodeKind.EXCHANGE, None), *((NodeKind.QUEUE, queue_type) for queue_type in QueueType))
_SCOPE_RESOURCE_TYPES = {
    scope.value: frozenset(
        kind.value if queue_type is None else queue_type.value
        for kind, queue_type in _POLICY_TARGETS
        if _apply_to_matches(scope, kind, queue_type)
    )
    for scope in PolicyApplyTo
}


@dataclass(frozen=True, slots=True)
class CatchAllPolicyScope:
    """A literal catch-all declaration and its observed and unavailable selection evidence."""

    declaration: PolicyDeclaration
    selected_resources: tuple[NodeId, ...]
    missing_selections: tuple[PolicySelection, ...]


@dataclass(frozen=True, slots=True)
class PotentialPolicyPriorityTie:
    """Two declarations with identical pattern and priority and overlapping scopes."""

    first: PolicyDeclaration
    second: PolicyDeclaration


@dataclass(frozen=True, slots=True)
class PolicyShadowing:
    """A declaration whose scope overlaps higher-priority policies with the same pattern."""

    declaration: PolicyDeclaration
    higher_priority_policies: tuple[PolicyDeclaration, ...]
    covered_resource_types: tuple[str, ...]
    remaining_resource_types: tuple[str, ...]

    @property
    def fully_shadowed(self) -> bool:
        """Return whether the higher-priority policies cover every supported type in scope."""
        return not self.remaining_resource_types


def _selection(
    resource: NodeId, kind: PolicyKind, field: str, observation: QueueResponse | ExchangeResponse | None
) -> PolicySelection:
    if observation is None or field not in observation.model_fields_set:
        return PolicySelection(resource, kind)
    name = observation.policy if kind is PolicyKind.REGULAR else observation.operator_policy
    if name is None:
        return PolicySelection(resource, kind, PolicySelectionStatus.NO_SELECTION)
    if not name:
        return PolicySelection(resource, kind)
    return PolicySelection(resource, kind, PolicySelectionStatus.SELECTED, name)


def _selections(
    resources: Collection[NodeId], observations: dict[NodeId, QueueResponse | ExchangeResponse]
) -> tuple[PolicySelection, ...]:
    return tuple(
        _selection(resource, kind, field, observations.get(resource))
        for resource in sorted(resources, key=node_sort_key)
        for kind, field in _SELECTION_FIELDS
    )


def _declarations(
    definitions: ClusterDefinitionsResponse, cluster_id: str | None
) -> tuple[list[PolicyDeclaration], set[PolicyId]]:
    declarations = [
        PolicyDeclaration(
            PolicyId(policy.vhost, policy.name, PolicyKind.REGULAR, cluster_id),
            policy.pattern,
            policy.apply_to,
            policy.priority,
        )
        for policy in definitions.policies
    ]
    unreadable: set[PolicyId] = set()
    for parameter in definitions.parameters:
        if parameter.component != "operator_policy":
            continue
        policy_id = PolicyId(parameter.vhost, parameter.name, PolicyKind.OPERATOR, cluster_id)
        try:
            operator = parameter.as_operator_policy()
        except ValidationError:
            unreadable.add(policy_id)
            continue
        if operator is not None:
            declarations.append(PolicyDeclaration(policy_id, operator.pattern, operator.apply_to, operator.priority))
    return declarations, unreadable


def _declaration_sort_key(declaration: PolicyDeclaration) -> tuple[tuple[int, str], str, str, str, str, str, int]:
    policy = declaration.id
    return (
        optional_string_sort_key(policy.cluster_id),
        policy.vhost,
        policy.kind.value,
        policy.name,
        declaration.pattern,
        declaration.apply_to,
        declaration.priority,
    )


def _unambiguous_declarations(topology: ClusterTopology) -> list[PolicyDeclaration]:
    declarations = {row.declaration for row in topology.policy_inventory.policies}
    counts = Counter(declaration.id for declaration in declarations)
    return sorted(
        (declaration for declaration in declarations if counts[declaration.id] == 1), key=_declaration_sort_key
    )


def _pattern_group_key(declaration: PolicyDeclaration) -> tuple[str | None, str, PolicyKind, str]:
    policy = declaration.id
    return policy.cluster_id, policy.vhost, policy.kind, declaration.pattern


def capture_policy_inventory(
    definitions: ClusterDefinitionsResponse,
    *,
    cluster_id: str | None,
    queues: frozenset[QueueNode],
    exchanges: frozenset[ExchangeNode],
    observed_queues: tuple[QueueResponse, ...],
    observed_exchanges: tuple[ExchangeResponse, ...],
) -> PolicyInventory:
    """Project the declaration headers and named, null or missing selection evidence."""
    resource_types: dict[NodeId, str | None] = {queue.id: queue.queue_type for queue in queues}
    resource_types.update((exchange.id, None) for exchange in exchanges)
    observations: dict[NodeId, QueueResponse | ExchangeResponse] = {}
    observed_only_queue_types: list[tuple[NodeId, str]] = []
    for kind, observed in ((NodeKind.QUEUE, observed_queues), (NodeKind.EXCHANGE, observed_exchanges)):
        for observation in observed:
            resource = NodeId(observation.vhost, observation.name, kind, cluster_id)
            observations[resource] = observation
            if kind == NodeKind.QUEUE and resource not in resource_types:
                observed_only_queue_types.append((resource, observation.type))
            resource_types.setdefault(resource, observation.type if kind == NodeKind.QUEUE else None)
    selections = _selections(resource_types.keys(), observations)

    declarations, unreadable = _declarations(definitions, cluster_id)
    counts = Counter(declaration.id for declaration in declarations)
    compatible_scopes = {
        item.id: item.apply_to for item in declarations if counts[item.id] == 1 and item.id not in unreadable
    }
    selected: dict[PolicyId, list[NodeId]] = defaultdict(list)
    for selection in selections:
        policy_id = selection.policy_id
        if policy_id is not None and (scope := compatible_scopes.get(policy_id)) is not None:
            resource = selection.resource
            if _apply_to_matches(scope, resource.kind, resource_types[resource]):
                selected[policy_id].append(resource)

    return PolicyInventory(
        tuple(
            PolicyCoverage(item, tuple(selected.get(item.id, ())))
            for item in sorted(declarations, key=_declaration_sort_key)
        ),
        selections,
        _observed_only_queue_types=tuple(sorted(observed_only_queue_types, key=lambda item: node_sort_key(item[0]))),
    )


def policy_inventory(topology: ClusterTopology) -> PolicyInventory:
    """Read the captured inventory or supply missing rows for a hand-built graph."""
    captured = topology.policy_inventory
    if captured.selections or captured.policies:
        return captured
    resources = {queue.id for queue in topology.queues} | {exchange.id for exchange in topology.exchanges}
    return PolicyInventory(selections=_selections(resources, {}))


def catch_all_policy_scopes(topology: ClusterTopology) -> tuple[CatchAllPolicyScope, ...]:
    """Return literal catch-all declarations with the applicable selection evidence."""
    inventory = topology.policy_inventory
    catch_alls = [row for row in inventory.policies if row.declaration.pattern == ".*"]
    if not catch_alls:
        return ()

    queue_types = dict(inventory._observed_only_queue_types)
    queue_types.update((queue.id, queue.queue_type) for queue in topology.queues)
    missing: dict[tuple[str, PolicyKind], list[PolicySelection]] = defaultdict(list)
    for selection in sorted(inventory.missing_selections, key=lambda row: node_sort_key(row.resource)):
        missing[selection.resource.vhost, selection.kind].append(selection)

    findings = []
    for row in sorted(catch_alls, key=lambda row: _declaration_sort_key(row.declaration)):
        declaration = row.declaration
        missing_in_scope = tuple(
            selection
            for selection in missing[declaration.id.vhost, declaration.id.kind]
            if _apply_to_matches(declaration.apply_to, selection.resource.kind, queue_types.get(selection.resource))
        )
        findings.append(
            CatchAllPolicyScope(
                declaration,
                tuple(sorted(row.selected_resources, key=node_sort_key)),
                missing_in_scope,
            )
        )
    return tuple(findings)


def potential_policy_priority_ties(topology: ClusterTopology) -> tuple[PotentialPolicyPriorityTie, ...]:
    """Return unordered pairs of distinct policies whose captured selectors can tie."""
    groups: dict[tuple[str | None, str, PolicyKind, str, int], list[PolicyDeclaration]] = defaultdict(list)
    for declaration in _unambiguous_declarations(topology):
        groups[*_pattern_group_key(declaration), declaration.priority].append(declaration)

    ties = (
        PotentialPolicyPriorityTie(first, second)
        for group in groups.values()
        for first, second in combinations(group, 2)
        if _SCOPE_RESOURCE_TYPES.get(first.apply_to, frozenset())
        & _SCOPE_RESOURCE_TYPES.get(second.apply_to, frozenset())
    )
    return tuple(sorted(ties, key=lambda row: (_declaration_sort_key(row.first), _declaration_sort_key(row.second))))


def policy_shadowing(topology: ClusterTopology) -> tuple[PolicyShadowing, ...]:
    """Report coverage by higher priorities within each group of identical patterns."""
    declarations = _unambiguous_declarations(topology)
    groups: dict[tuple[str | None, str, PolicyKind, str], list[PolicyDeclaration]] = defaultdict(list)
    for declaration in declarations:
        groups[_pattern_group_key(declaration)].append(declaration)

    findings = []
    for declaration in declarations:
        resource_types = _SCOPE_RESOURCE_TYPES.get(declaration.apply_to, frozenset())
        higher_priority_policies = []
        covered: set[str] = set()
        for candidate in groups[_pattern_group_key(declaration)]:
            if candidate.priority <= declaration.priority:
                continue
            overlap = resource_types & _SCOPE_RESOURCE_TYPES.get(candidate.apply_to, frozenset())
            if overlap:
                higher_priority_policies.append(candidate)
                covered.update(overlap)

        if covered:
            findings.append(
                PolicyShadowing(
                    declaration,
                    tuple(higher_priority_policies),
                    tuple(sorted(covered)),
                    tuple(sorted(resource_types - covered)),
                )
            )
    return tuple(findings)
