"""Evaluate caller-defined queue contracts from captured policy and setting evidence."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from rabbitmq_management_sdk.exceptions import TopologyAnalysisError, TopologyValidationError
from rabbitmq_management_sdk.topology.dead_letter import (
    _captured_exchange_ids,
    _comparable_dead_letter_exchange,
    _dead_letter_edges,
)
from rabbitmq_management_sdk.topology.models import (
    ConfigurationStatus,
    ConfigurationUncertainty,
    ConfigurationValue,
    NodeId,
    NodeKind,
    PolicyId,
    PolicySelection,
    PolicySelectionStatus,
    QueueNode,
)
from rabbitmq_management_sdk.topology.queue_configuration import _comparable_setting
from rabbitmq_management_sdk.topology.queue_limits import _retained_queue_limits
from rabbitmq_management_sdk.topology.routing_contracts import RoutingVerdict, _combined_verdict

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rabbitmq_management_sdk.topology.models import ClusterTopology, PolicyKind, TopologyEdge
    from rabbitmq_management_sdk.topology.queue_configuration import _ResolvedSetting


class PolicyConditionKind(StrEnum):
    """Predicates over captured queue selection and effective settings."""

    SELECTS_POLICY = "selects_policy"
    BYTE_LIMIT_AT_MOST = "byte_limit_at_most"
    DEAD_LETTER_EXCHANGE_IS = "dead_letter_exchange_is"


@dataclass(frozen=True, slots=True)
class PolicyCondition:
    """One condition and the policy identity, byte ceiling, or exchange identity it expects."""

    kind: PolicyConditionKind
    expected: PolicyId | int | NodeId

    def __post_init__(self) -> None:
        if not isinstance(self.kind, PolicyConditionKind):
            raise TopologyValidationError("PolicyCondition.kind must be PolicyConditionKind")
        if self.kind is PolicyConditionKind.SELECTS_POLICY and (
            not isinstance(self.expected, PolicyId) or not self.expected.name
        ):
            raise TopologyValidationError("selects_policy requires a PolicyId with a nonempty name")
        if self.kind is PolicyConditionKind.BYTE_LIMIT_AT_MOST and (
            type(self.expected) is not int or self.expected < 0
        ):
            raise TopologyValidationError("byte_limit_at_most requires a nonnegative integer")
        if self.kind is PolicyConditionKind.DEAD_LETTER_EXCHANGE_IS and (
            not isinstance(self.expected, NodeId) or self.expected.kind != NodeKind.EXCHANGE
        ):
            raise TopologyValidationError("dead_letter_exchange_is requires an exchange NodeId")

    @classmethod
    def selects_policy(cls, policy: PolicyId) -> PolicyCondition:
        """Require the exact broker-reported policy in the specified namespace."""
        return cls(PolicyConditionKind.SELECTS_POLICY, policy)

    @classmethod
    def byte_limit_at_most(cls, limit: int) -> PolicyCondition:
        """Require an effective byte limit no greater than the supplied ceiling."""
        return cls(PolicyConditionKind.BYTE_LIMIT_AT_MOST, limit)

    @classmethod
    def dead_letter_exchange_is(cls, exchange: NodeId) -> PolicyCondition:
        """Require the specified configured dead-letter exchange."""
        return cls(PolicyConditionKind.DEAD_LETTER_EXCHANGE_IS, exchange)


@dataclass(frozen=True, slots=True)
class PolicyContract:
    """Named conditions that must all hold for one queue's captured configuration."""

    name: str
    queue: NodeId
    conditions: tuple[PolicyCondition, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise TopologyValidationError("PolicyContract.name must be a nonempty string")
        if not isinstance(self.queue, NodeId) or self.queue.kind != NodeKind.QUEUE:
            raise TopologyValidationError("PolicyContract.queue must be a queue NodeId")
        if (
            not isinstance(self.conditions, tuple)
            or not self.conditions
            or any(not isinstance(condition, PolicyCondition) for condition in self.conditions)
        ):
            raise TopologyValidationError(
                "PolicyContract.conditions must be a nonempty tuple of PolicyCondition values"
            )
        for condition in self.conditions:
            expected = condition.expected
            if isinstance(expected, (PolicyId, NodeId)) and (expected.cluster_id, expected.vhost) != (
                self.queue.cluster_id,
                self.queue.vhost,
            ):
                raise TopologyValidationError("PolicyContract targets must share the queue's cluster and vhost")


@dataclass(frozen=True, slots=True)
class PolicyConditionResult:
    """One condition's verdict and retained evidence, when available."""

    condition: PolicyCondition
    verdict: RoutingVerdict
    evidence: PolicySelection | _ResolvedSetting | None = None


@dataclass(frozen=True, slots=True)
class PolicyContractResult:
    """Condition results in the contract's declared order."""

    contract: PolicyContract
    conditions: tuple[PolicyConditionResult, ...]

    @property
    def verdict(self) -> RoutingVerdict:
        """Combine condition verdicts with AND."""
        return _combined_verdict(result.verdict for result in self.conditions)


def _evaluate_condition(
    condition: PolicyCondition,
    resource: NodeId,
    queue: QueueNode | None,
    selections: Mapping[tuple[NodeId, PolicyKind], PolicySelection],
    dead_letters: Sequence[TopologyEdge],
    captured_exchanges: set[NodeId],
) -> PolicyConditionResult:
    expected = condition.expected
    if isinstance(expected, PolicyId):
        selection = selections.get((resource, expected.kind))
        if selection is None and queue is not None:
            selection = PolicySelection(resource, expected.kind)
        if selection is None or selection.status is PolicySelectionStatus.NOT_CAPTURED:
            return PolicyConditionResult(condition, RoutingVerdict.UNDETERMINED, selection)
        verdict = RoutingVerdict.SATISFIED if selection.policy_id == expected else RoutingVerdict.VIOLATED
        return PolicyConditionResult(condition, verdict, selection)

    if queue is None:
        return PolicyConditionResult(condition, RoutingVerdict.UNDETERMINED)
    if isinstance(expected, int):
        limits = _retained_queue_limits(queue)
        limit = limits.stream_max_length_bytes if queue.queue_type == "stream" else limits.max_length_bytes
        if limit.value is not None and limit.value < 0:
            limit = ConfigurationValue(evidence=limit.evidence, uncertainties=(ConfigurationUncertainty.INVALID_VALUE,))
        actual = _comparable_setting(limit)
        satisfied = isinstance(actual.value, int) and actual.value <= expected
    else:
        actual = _comparable_dead_letter_exchange(queue, dead_letters, captured_exchanges)
        satisfied = actual.value == expected.name
    if actual.status is ConfigurationStatus.UNKNOWN:
        return PolicyConditionResult(condition, RoutingVerdict.UNDETERMINED, actual)
    return PolicyConditionResult(condition, RoutingVerdict.SATISFIED if satisfied else RoutingVerdict.VIOLATED, actual)


def _validate_policy_contracts(contracts: Sequence[PolicyContract]) -> None:
    if (
        not isinstance(contracts, Sequence)
        or isinstance(contracts, (str, bytes))
        or any(not isinstance(contract, PolicyContract) for contract in contracts)
    ):
        raise TopologyAnalysisError("contracts must be a sequence of PolicyContract values")


def evaluate_policy_contracts(
    topology: ClusterTopology, contracts: Sequence[PolicyContract]
) -> tuple[PolicyContractResult, ...]:
    """Evaluate a batch against retained selections and effective queue settings."""
    _validate_policy_contracts(contracts)
    if not contracts:
        return ()

    resources = {contract.queue for contract in contracts}
    selections = {
        (row.resource, row.kind): row for row in topology.policy_inventory.selections if row.resource in resources
    }
    needs_dlx = any(
        condition.kind is PolicyConditionKind.DEAD_LETTER_EXCHANGE_IS
        for contract in contracts
        for condition in contract.conditions
    )
    edges = _dead_letter_edges(topology) if needs_dlx else {}
    captured_exchanges = _captured_exchange_ids(topology) if needs_dlx else set()

    results = []
    for contract in contracts:
        node = topology.nodes_by_id.get(contract.queue)
        queue = node if isinstance(node, QueueNode) else None
        conditions = tuple(
            _evaluate_condition(
                condition, contract.queue, queue, selections, edges.get(contract.queue, ()), captured_exchanges
            )
            for condition in contract.conditions
        )
        results.append(PolicyContractResult(contract, conditions))
    return tuple(results)
