"""Inventory captured policy selections and compare declaration scopes."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import combinations
from typing import TYPE_CHECKING, Literal

from pydantic import ValidationError

from rabbitmq_management_sdk._capture_text import _is_opaque_capture_text, _is_redaction_placeholder
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import QueueType
from rabbitmq_management_sdk.resources.v4.policies.schemas.common import PolicyApplyTo
from rabbitmq_management_sdk.topology.models import (
    _PREDECLARED_EXCHANGE_TYPES,
    NodeId,
    NodeKind,
    PolicyCoverage,
    PolicyDeclaration,
    PolicyExchangeReference,
    PolicyExchangeReferenceKind,
    PolicyExchangeReferenceStatus,
    PolicyId,
    PolicyInventory,
    PolicyKind,
    PolicySelection,
    PolicySelectionStatus,
)
from rabbitmq_management_sdk.topology.ordering import node_sort_key, optional_string_sort_key
from rabbitmq_management_sdk.topology.policy_routes import _apply_to_matches, _policy_selection_captured

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
        ClusterDefinitionsResponse,
        ExportPolicySettings,
    )
    from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
    from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse
    from rabbitmq_management_sdk.topology.models import (
        ClusterTopology,
        ExchangeNode,
        QueueNode,
        _DeclaredPolicySettings,
    )


_SELECTION_KINDS = (PolicyKind.REGULAR, PolicyKind.OPERATOR)
_POLICY_TARGETS = ((NodeKind.EXCHANGE, None), *((NodeKind.QUEUE, queue_type) for queue_type in QueueType))
_SCOPE_RESOURCE_TYPES = {
    scope.value: frozenset(
        kind.value if queue_type is None else queue_type.value
        for kind, queue_type in _POLICY_TARGETS
        if _apply_to_matches(scope, kind, queue_type)
    )
    for scope in PolicyApplyTo
}
_CLASSIC_AND_QUORUM = frozenset({"classic", "quorum"})
_TIE_SETTING_RESOURCE_TYPES = {
    "alternate-exchange": frozenset({"exchange"}),
    "dead-letter-exchange": _CLASSIC_AND_QUORUM,
    "dead-letter-routing-key": _CLASSIC_AND_QUORUM,
    "dead-letter-strategy": frozenset({"quorum"}),
    "delivery-limit": frozenset({"quorum"}),
    "expires": _CLASSIC_AND_QUORUM,
    "max-age": frozenset({"stream"}),
    "max-length": _CLASSIC_AND_QUORUM,
    "max-length-bytes": _SCOPE_RESOURCE_TYPES["queues"],
    "message-ttl": _CLASSIC_AND_QUORUM,
    "overflow": _CLASSIC_AND_QUORUM,
}
# A queue rejects the entire policy when its definition contains any of the
# queue type's unsupported keys. These exclusions are shared by 4.2 and 4.3.
_STREAM_POLICY_KEYS = frozenset({"max-age", "stream-max-segment-size-bytes", "initial-cluster-size"})
_QUORUM_POLICY_KEYS = frozenset(
    {"delivery-limit", "dead-letter-strategy", "max-in-memory-length", "max-in-memory-bytes", "target-group-size"}
)
_CLASSIC_POLICY_KEYS = frozenset(
    {
        "max-priority",
        "queue-mode",
        "queue-master-locator",
        "ha-mode",
        "ha-params",
        "ha-sync-mode",
        "ha-promote-on-shutdown",
        "ha-promote-on-failure",
    }
)
_UNSUPPORTED_QUEUE_POLICY_KEYS = {
    "classic": _STREAM_POLICY_KEYS | _QUORUM_POLICY_KEYS,
    "quorum": _STREAM_POLICY_KEYS | _CLASSIC_POLICY_KEYS,
    "stream": _CLASSIC_POLICY_KEYS
    | _QUORUM_POLICY_KEYS
    | {
        "expires",
        "message-ttl",
        "dead-letter-exchange",
        "dead-letter-routing-key",
        "max-length",
        "overflow",
    },
}
_QUEUE_POLICY_ELIGIBILITY_KEYS = frozenset().union(*_UNSUPPORTED_QUEUE_POLICY_KEYS.values())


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
class PolicySettingDifference:
    """Unequal declared values for a supported key. None means the key was omitted."""

    key: str
    first_value: str | int | None
    second_value: str | int | None
    resource_types: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PolicyPriorityTieConsequence:
    """Setting differences and separately observed selections in a tie's shared scope."""

    tie: PotentialPolicyPriorityTie
    differences: tuple[PolicySettingDifference, ...]
    unavailable_keys: tuple[str, ...]
    first_selected_resources: tuple[NodeId, ...]
    second_selected_resources: tuple[NodeId, ...]


@dataclass(frozen=True, slots=True)
class PolicyShadowing:
    """A declaration sharing eligible resource types with higher-priority policies of the same pattern."""

    declaration: PolicyDeclaration
    higher_priority_policies: tuple[PolicyDeclaration, ...]
    covered_resource_types: tuple[str, ...]
    remaining_resource_types: tuple[str, ...]

    @property
    def fully_shadowed(self) -> bool:
        """Return whether the higher-priority policies cover every eligible type in scope."""
        return not self.remaining_resource_types


def _selection(
    resource: NodeId, kind: PolicyKind, observation: QueueResponse | ExchangeResponse | None
) -> PolicySelection:
    field: Literal["policy", "operator_policy"] = "policy" if kind is PolicyKind.REGULAR else "operator_policy"
    if observation is None or not _policy_selection_captured(observation, field):
        return PolicySelection(resource, kind)
    name = observation.policy if kind is PolicyKind.REGULAR else observation.operator_policy
    if name is None:
        return PolicySelection(resource, kind, PolicySelectionStatus.NO_SELECTION)
    return PolicySelection(resource, kind, PolicySelectionStatus.SELECTED, name)


def _selections(
    resources: Collection[NodeId], observations: dict[NodeId, QueueResponse | ExchangeResponse]
) -> tuple[PolicySelection, ...]:
    return tuple(
        _selection(resource, kind, observations.get(resource))
        for resource in sorted(resources, key=node_sort_key)
        for kind in _SELECTION_KINDS
    )


def _declarations(
    definitions: ClusterDefinitionsResponse, cluster_id: str | None
) -> tuple[list[tuple[PolicyDeclaration, ExportPolicySettings]], set[PolicyId]]:
    declarations = [
        (
            PolicyDeclaration(
                PolicyId(policy.vhost, policy.name, PolicyKind.REGULAR, cluster_id),
                policy.pattern,
                policy.apply_to,
                policy.priority,
            ),
            policy.definition,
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
            declarations.append(
                (
                    PolicyDeclaration(policy_id, operator.pattern, operator.apply_to, operator.priority),
                    operator.definition,
                )
            )
    return declarations, unreadable


def _policy_id_sort_key(policy: PolicyId) -> tuple[tuple[int, str], str, str, str]:
    return optional_string_sort_key(policy.cluster_id), policy.vhost, policy.kind.value, policy.name


def _declaration_sort_key(
    declaration: PolicyDeclaration,
) -> tuple[tuple[int, str], str, str, str, str, str, int | float]:
    return (*_policy_id_sort_key(declaration.id), declaration.pattern, declaration.apply_to, declaration.priority)


def _exchange_references(
    declarations: list[tuple[PolicyDeclaration, ExportPolicySettings]],
    captured_resources: Collection[NodeId],
    declared_vhosts: frozenset[str],
    exchange_listing_complete: bool,
) -> tuple[PolicyExchangeReference, ...]:
    references: set[PolicyExchangeReference] = set()
    for declaration, settings in declarations:
        policy = declaration.id
        for kind in PolicyExchangeReferenceKind:
            name = settings.root.get(kind.value)
            if not isinstance(name, str):
                continue
            target = NodeId(policy.vhost, name, NodeKind.EXCHANGE, policy.cluster_id)
            if _is_redaction_placeholder(name):
                status = PolicyExchangeReferenceStatus.UNDETERMINED
            elif target in captured_resources or (
                name in _PREDECLARED_EXCHANGE_TYPES and policy.vhost in declared_vhosts
            ):
                status = PolicyExchangeReferenceStatus.PRESENT
            elif exchange_listing_complete:
                status = PolicyExchangeReferenceStatus.MISSING
            else:
                status = PolicyExchangeReferenceStatus.UNDETERMINED
            references.add(PolicyExchangeReference(policy, kind, target, status))
    return tuple(sorted(references, key=lambda row: (_policy_id_sort_key(row.policy), row.kind.value, row.target.name)))


def _comparable_scalar(value: object, *, confirmed_exchange: bool) -> str | int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        opaque = _is_redaction_placeholder(value) if confirmed_exchange else _is_opaque_capture_text(value)
        if not opaque:
            return str(value)
    return None


def _capture_tie_settings(
    declarations: list[tuple[PolicyDeclaration, ExportPolicySettings]],
    unreadable: set[PolicyId],
    references: tuple[PolicyExchangeReference, ...],
) -> tuple[tuple[PolicyId, _DeclaredPolicySettings], ...]:
    confirmed_targets = {
        (row.policy, row.kind.value, row.target.name)
        for row in references
        if row.status == PolicyExchangeReferenceStatus.PRESENT
    }
    settings_by_policy: dict[PolicyId, dict[str, str | int | None]] = {}
    for declaration, definition in declarations:
        policy = declaration.id
        if policy in unreadable:
            continue
        settings: Mapping[str, object] = definition.root
        comparable: dict[str, str | int | None] = dict.fromkeys(_QUEUE_POLICY_ELIGIBILITY_KEYS & settings.keys())
        for key in _TIE_SETTING_RESOURCE_TYPES.keys() & settings.keys():
            value = settings[key]
            confirmed_exchange = isinstance(value, str) and (policy, key, value) in confirmed_targets
            comparable[key] = _comparable_scalar(value, confirmed_exchange=confirmed_exchange)
        if (previous := settings_by_policy.get(policy)) is not None:
            for key in previous.keys() | comparable.keys():
                value = comparable.get(key)
                comparable[key] = value if value == previous.get(key) else None
        settings_by_policy[policy] = comparable
    return tuple(
        (policy, tuple(sorted(settings_by_policy[policy].items())))
        for policy in sorted(settings_by_policy, key=_policy_id_sort_key)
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


def _excluded_queue_types(settings: Collection[str]) -> tuple[str, ...]:
    return tuple(
        queue_type for queue_type, keys in _UNSUPPORTED_QUEUE_POLICY_KEYS.items() if not keys.isdisjoint(settings)
    )


def capture_policy_inventory(
    definitions: ClusterDefinitionsResponse,
    *,
    cluster_id: str | None,
    queues: frozenset[QueueNode],
    exchanges: frozenset[ExchangeNode],
    observed_queues: tuple[QueueResponse, ...],
    observed_exchanges: tuple[ExchangeResponse, ...],
    exchange_listing_complete: bool,
) -> PolicyInventory:
    """Project declaration headers, supported settings, references, and selections."""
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

    declarations_with_settings, unreadable = _declarations(definitions, cluster_id)
    declarations = [declaration for declaration, _ in declarations_with_settings]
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

    references = _exchange_references(
        declarations_with_settings,
        resource_types.keys(),
        frozenset(vhost.name for vhost in definitions.vhosts),
        exchange_listing_complete,
    )
    return PolicyInventory(
        tuple(
            PolicyCoverage(item, tuple(selected.get(item.id, ())))
            for item in sorted(declarations, key=_declaration_sort_key)
        ),
        selections,
        _observed_only_queue_types=tuple(sorted(observed_only_queue_types, key=lambda item: node_sort_key(item[0]))),
        exchange_references=references,
        _tie_settings=_capture_tie_settings(declarations_with_settings, unreadable, references),
    )


def policy_inventory(topology: ClusterTopology) -> PolicyInventory:
    """Read the captured inventory or supply missing rows for a hand-built graph."""
    captured = topology.policy_inventory
    if captured.selections or captured.policies or captured.exchange_references:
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
    groups: dict[tuple[str | None, str, PolicyKind, str, int | float], list[PolicyDeclaration]] = defaultdict(list)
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


def _setting_differences(
    first: Mapping[str, str | int | None] | None,
    second: Mapping[str, str | int | None] | None,
    overlap: frozenset[str],
) -> tuple[tuple[PolicySettingDifference, ...], tuple[str, ...]]:
    differences = []
    unavailable = []
    for key, setting_types in _TIE_SETTING_RESOURCE_TYPES.items():
        resource_types = overlap & setting_types
        if not resource_types:
            continue
        if (
            first is None
            or second is None
            or (key in first and first[key] is None)
            or (key in second and second[key] is None)
        ):
            unavailable.append(key)
        elif first.get(key) != second.get(key):
            differences.append(
                PolicySettingDifference(key, first.get(key), second.get(key), tuple(sorted(resource_types)))
            )
    return tuple(differences), tuple(unavailable)


def policy_priority_tie_consequences(
    topology: ClusterTopology, ties: tuple[PotentialPolicyPriorityTie, ...]
) -> tuple[PolicyPriorityTieConsequence, ...]:
    """Compare supported settings for each tie and attach broker-reported evidence."""
    if not ties:
        return ()
    inventory = topology.policy_inventory
    definitions = {policy: dict(settings) for policy, settings in inventory._tie_settings}
    excluded_queue_types = {policy: _excluded_queue_types(settings) for policy, settings in definitions.items()}
    queue_types = dict(inventory._observed_only_queue_types)
    queue_types.update((queue.id, queue.queue_type) for queue in topology.queues)
    selected: dict[PolicyId, list[tuple[NodeId, str]]] = defaultdict(list)
    for row in sorted(inventory.selections, key=lambda row: node_sort_key(row.resource)):
        resource = row.resource
        resource_type = "exchange" if resource.kind == NodeKind.EXCHANGE else queue_types.get(resource)
        if (policy := row.policy_id) is not None and resource_type is not None:
            selected[policy].append((resource, resource_type))

    results = []
    for tie in ties:
        first, second = tie.first, tie.second
        overlap = _SCOPE_RESOURCE_TYPES[first.apply_to] & _SCOPE_RESOURCE_TYPES[second.apply_to]
        applicable = overlap.difference(excluded_queue_types.get(first.id, ()), excluded_queue_types.get(second.id, ()))
        differences, unavailable = _setting_differences(
            definitions.get(first.id), definitions.get(second.id), applicable
        )
        results.append(
            PolicyPriorityTieConsequence(
                tie,
                differences,
                unavailable,
                tuple(resource for resource, kind in selected.get(first.id, ()) if kind in overlap),
                tuple(resource for resource, kind in selected.get(second.id, ()) if kind in overlap),
            )
        )
    return tuple(results)


def policy_shadowing(topology: ClusterTopology) -> tuple[PolicyShadowing, ...]:
    """Report coverage by eligible higher-priority policies with identical patterns."""
    declarations = _unambiguous_declarations(topology)
    definitions = {policy: dict(settings) for policy, settings in topology.policy_inventory._tie_settings}
    groups: dict[tuple[str | None, str, PolicyKind, str], list[PolicyDeclaration]] = defaultdict(list)
    eligible_types = {}
    for declaration in declarations:
        groups[_pattern_group_key(declaration)].append(declaration)
        scope = _SCOPE_RESOURCE_TYPES.get(declaration.apply_to, frozenset())
        eligible_types[declaration.id] = scope.difference(_excluded_queue_types(definitions.get(declaration.id) or ()))

    findings = []
    for declaration in declarations:
        resource_types = eligible_types[declaration.id]
        higher_priority_policies = []
        covered: set[str] = set()
        for candidate in groups[_pattern_group_key(declaration)]:
            if candidate.priority <= declaration.priority:
                continue
            overlap = resource_types & eligible_types[candidate.id]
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
