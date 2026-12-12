"""Immutable results from comparing two captures of one cluster."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from rabbitmq_management_sdk.topology.models import NodeId, PolicyId
from rabbitmq_management_sdk.topology.routing_contracts import RoutingVerdict
from rabbitmq_management_sdk.topology.vhost_permissions import (
    VhostLimit,
    VhostPermission,
    VhostTopicPermission,
)

if TYPE_CHECKING:
    from rabbitmq_management_sdk.topology.models import ConfigurationValue, PolicySelection, TopologyEdge
    from rabbitmq_management_sdk.topology.policy_contracts import PolicyContract, PolicyContractResult
    from rabbitmq_management_sdk.topology.routing_contracts import RoutingContract, RoutingContractResult


class ComparisonGap(StrEnum):
    """Evidence that limits a category or contract outcome on one side."""

    OUTSIDE_SHARED_SCOPE = "outside_shared_scope"
    DEFINITIONS_NOT_CAPTURED = "definitions_not_captured"
    VHOSTS_NOT_CAPTURED = "vhosts_not_captured"
    QUEUES_NOT_CAPTURED = "queues_not_captured"
    EXCHANGES_NOT_CAPTURED = "exchanges_not_captured"
    PARAMETERS_NOT_CAPTURED = "parameters_not_captured"
    POLICIES_NOT_CAPTURED = "policies_not_captured"
    USERS_NOT_CAPTURED = "users_not_captured"
    USER_NOT_DECLARED = "user_not_declared"
    PERMISSIONS_NOT_CAPTURED = "permissions_not_captured"
    TOPIC_PERMISSIONS_NOT_CAPTURED = "topic_permissions_not_captured"
    BINDINGS_NOT_CAPTURED = "bindings_not_captured"
    BINDING_ARGUMENTS_UNAVAILABLE = "binding_arguments_unavailable"
    AMBIGUOUS_DECLARATION = "ambiguous_declaration"
    OBSERVATIONS_NOT_CAPTURED = "observations_not_captured"
    OBSERVATION_SCOPE_INCOMPLETE = "observation_scope_incomplete"


@dataclass(frozen=True, slots=True)
class ComparisonEvidence:
    """Ordered gaps for each side of a category comparison."""

    before: tuple[ComparisonGap, ...] = ()
    after: tuple[ComparisonGap, ...] = ()

    @property
    def indeterminate(self) -> bool:
        """Whether the evidence leaves part of the comparison unresolved."""
        return bool(self.before or self.after)


@dataclass(frozen=True, slots=True)
class DeclarationChange[T: (str, NodeId, PolicyId)]:
    """Changed or unavailable captured attributes of a shared declaration."""

    identity: T
    changed_fields: tuple[str, ...]
    indeterminate_fields: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeclarationComparison[T: (str, NodeId, PolicyId)]:
    """Declared identities added or removed, and attributes of shared identities."""

    added: tuple[T, ...] = ()
    removed: tuple[T, ...] = ()
    attributes: tuple[DeclarationChange[T], ...] = ()
    evidence: ComparisonEvidence = field(default_factory=ComparisonEvidence)

    @property
    def indeterminate(self) -> bool:
        """Whether declaration coverage or attribute comparison is incomplete."""
        return self.evidence.indeterminate or any(row.indeterminate_fields for row in self.attributes)


@dataclass(frozen=True, slots=True)
class BindingComparison:
    """Added and removed captured binding identities in canonical edge order."""

    added: tuple[TopologyEdge, ...] = ()
    removed: tuple[TopologyEdge, ...] = ()
    evidence: ComparisonEvidence = field(default_factory=ComparisonEvidence)

    @property
    def indeterminate(self) -> bool:
        """Whether some binding identities could not be compared."""
        return self.evidence.indeterminate


@dataclass(frozen=True, slots=True)
class PermissionId:
    """Same-cluster grant identity, with an exchange on topic grants."""

    cluster_id: str
    vhost: str
    principal: str
    exchange: str | None = None


@dataclass(frozen=True, slots=True)
class PermissionChange[T: (VhostPermission, VhostTopicPermission)]:
    """Distinct grant declarations for one identity on each side.

    An empty tuple establishes absence within scope. None marks an omitted
    section. Multiple values on a side preserve conflicting declarations.
    """

    identity: PermissionId
    before: tuple[T, ...] | None
    after: tuple[T, ...] | None


@dataclass(frozen=True, slots=True)
class PermissionComparison[T: (VhostPermission, VhostTopicPermission)]:
    """Declaration changes and conflicts for one permission category.

    A conflict can accompany a confirmed addition or removal of the identity.
    Rows use vhost, principal and, for topic grants, exchange order.
    """

    added: tuple[PermissionChange[T], ...] = ()
    removed: tuple[PermissionChange[T], ...] = ()
    changed: tuple[PermissionChange[T], ...] = ()
    ambiguous: tuple[PermissionChange[T], ...] = ()
    evidence: ComparisonEvidence = field(default_factory=ComparisonEvidence)

    @property
    def indeterminate(self) -> bool:
        """Whether scope, section presence, or conflicts limit the comparison."""
        return self.evidence.indeterminate or bool(self.ambiguous)


type _PermissionField = Literal["configure", "write", "read"]


@dataclass(frozen=True, slots=True)
class PermissionFieldChange:
    """A literal field delta from unambiguous captured grant evidence.

    None means that side establishes the absence of the grant. An empty
    string is a captured pattern.
    """

    identity: PermissionId
    field: _PermissionField
    before: str | None
    after: str | None

    @property
    def kind(self) -> Literal["grant_added", "grant_removed", "pattern_changed"]:
        """Identify a grant appearance, disappearance, or literal pattern edit."""
        if self.before is None:
            return "grant_added"
        if self.after is None:
            return "grant_removed"
        return "pattern_changed"

    @property
    def entered_wildcard(self) -> bool:
        """Whether the field entered the literal wildcard set."""
        return self.before != ".*" and self.after == ".*"

    @property
    def left_wildcard(self) -> bool:
        """Whether the field left the literal wildcard set."""
        return self.before == ".*" and self.after != ".*"


@dataclass(frozen=True, slots=True)
class PermissionExposureCounts:
    """Captured grant identities and confirmed wildcard fields in shared vhosts."""

    captured_ordinary_grant_count: int | None
    captured_topic_grant_count: int | None
    captured_ordinary_wildcard_count: int | None
    captured_topic_wildcard_count: int | None


@dataclass(frozen=True, slots=True)
class ManagementTagChange:
    """Cluster-level tag membership evidence for one principal."""

    before: tuple[str, ...] | None
    after: tuple[str, ...] | None
    evidence: ComparisonEvidence = field(default_factory=ComparisonEvidence)

    @property
    def added(self) -> tuple[str, ...] | None:
        """Return added tag names or None when either side is unavailable."""
        return None if self.before is None or self.after is None else tuple(sorted(set(self.after) - set(self.before)))

    @property
    def removed(self) -> tuple[str, ...] | None:
        """Return removed tag names or None when either side is unavailable."""
        return None if self.before is None or self.after is None else tuple(sorted(set(self.before) - set(self.after)))


@dataclass(frozen=True, slots=True)
class PrincipalPermissionExposureChange:
    """Captured grant changes and cluster-level tag evidence for one principal."""

    principal: str
    before: PermissionExposureCounts
    after: PermissionExposureCounts
    ordinary_vhosts_added: tuple[str, ...] = ()
    ordinary_vhosts_removed: tuple[str, ...] = ()
    topic_exchanges_added: tuple[tuple[str, str], ...] = ()
    topic_exchanges_removed: tuple[tuple[str, str], ...] = ()
    fields: tuple[PermissionFieldChange, ...] = ()
    ambiguous_permissions: tuple[PermissionChange[VhostPermission], ...] = ()
    ambiguous_topic_permissions: tuple[PermissionChange[VhostTopicPermission], ...] = ()
    management_tags: ManagementTagChange | None = None


@dataclass(frozen=True, slots=True)
class PermissionExposureComparison:
    """Changes and evidence gaps by exact principal name."""

    principals: tuple[PrincipalPermissionExposureChange, ...] = ()
    permissions_evidence: ComparisonEvidence = field(default_factory=ComparisonEvidence)
    topic_permissions_evidence: ComparisonEvidence = field(default_factory=ComparisonEvidence)
    users_evidence: ComparisonEvidence = field(default_factory=ComparisonEvidence)

    @property
    def indeterminate(self) -> bool:
        """Whether scope, section gaps, or unresolved declarations limit the comparison."""
        return (
            self.permissions_evidence.indeterminate
            or self.topic_permissions_evidence.indeterminate
            or self.users_evidence.indeterminate
            or any(
                row.management_tags is not None and row.management_tags.evidence.indeterminate
                for row in self.principals
            )
        )


@dataclass(frozen=True, slots=True)
class PolicySelectionChange:
    """Selection evidence for one shared resource and policy kind."""

    before: PolicySelection
    after: PolicySelection


@dataclass(frozen=True, slots=True)
class PolicySelectionComparison:
    """Changed selections and pairs with an unavailable observed selector."""

    changed: tuple[PolicySelectionChange, ...] = ()
    unavailable: tuple[PolicySelectionChange, ...] = ()
    evidence: ComparisonEvidence = field(default_factory=ComparisonEvidence)

    @property
    def indeterminate(self) -> bool:
        """Whether scope or missing selectors leave any selections unresolved."""
        return self.evidence.indeterminate or bool(self.unavailable)


@dataclass(frozen=True, slots=True)
class QueueSettingChange:
    """Before and after effective values for a setting on a shared queue."""

    queue: NodeId
    setting: str
    before: ConfigurationValue[int] | ConfigurationValue[str]
    after: ConfigurationValue[int] | ConfigurationValue[str]


@dataclass(frozen=True, slots=True)
class QueueSettingsComparison:
    """Effective queue setting changes and pairs with unresolved values."""

    changed: tuple[QueueSettingChange, ...] = ()
    unavailable: tuple[QueueSettingChange, ...] = ()
    evidence: ComparisonEvidence = field(default_factory=ComparisonEvidence)

    @property
    def indeterminate(self) -> bool:
        """Whether scope or unknown setting evidence limits the comparison."""
        return self.evidence.indeterminate or bool(self.unavailable)


type _VhostCapacityField = Literal["max_queues", "max_connections", "captured_queue_count"]


@dataclass(frozen=True, slots=True)
class VhostCapacity:
    """Captured vhost limits and the count of distinct queue declarations."""

    max_queues: VhostLimit
    max_connections: VhostLimit
    captured_queue_count: int | None

    @property
    def queue_limit_minus_captured_count(self) -> int | None:
        """Subtract captured declarations from a finite queue limit, including zero."""
        limit, count = self.max_queues.value, self.captured_queue_count
        if limit is None or limit < 0 or count is None:
            return None
        return limit - count


@dataclass(frozen=True, slots=True)
class VhostCapacityChange:
    """Capacity evidence for one vhost, with independent input changes and gaps.

    A None side means the inventories have no row for this name. Only the
    vhost declaration comparison can establish an addition or removal.
    """

    cluster_id: str
    vhost: str
    before: VhostCapacity | None
    after: VhostCapacity | None
    changed_fields: tuple[_VhostCapacityField, ...] = ()
    indeterminate_fields: tuple[_VhostCapacityField, ...] = ()
    declaration_change: Literal["added", "removed"] | None = None


@dataclass(frozen=True, slots=True)
class VhostCapacityComparison:
    """Vhost limit and declaration count changes or gaps in exact vhost name order."""

    vhosts: tuple[VhostCapacityChange, ...] = ()
    evidence: ComparisonEvidence = field(default_factory=ComparisonEvidence)

    @property
    def indeterminate(self) -> bool:
        """Whether scope or missing inputs leave part of the comparison unresolved."""
        return self.evidence.indeterminate or any(row.indeterminate_fields for row in self.vhosts)


@dataclass(frozen=True, slots=True)
class RoutingContractOutcome:
    """One side's evaluated result or the gaps that prevented evaluation."""

    result: RoutingContractResult | None = None
    gaps: tuple[ComparisonGap, ...] = ()

    @property
    def verdict(self) -> RoutingVerdict:
        """Return the evaluated verdict, or undetermined when evidence is missing."""
        return self.result.verdict if self.result is not None else RoutingVerdict.UNDETERMINED


@dataclass(frozen=True, slots=True)
class RoutingContractComparison:
    """Before and after outcomes for one publication contract."""

    contract: RoutingContract
    before: RoutingContractOutcome
    after: RoutingContractOutcome

    @property
    def indeterminate(self) -> bool:
        """Whether either capture leaves the contract verdict undetermined."""
        return RoutingVerdict.UNDETERMINED in (self.before.verdict, self.after.verdict)


@dataclass(frozen=True, slots=True)
class PolicyContractOutcome:
    """One side's policy contract result or the gaps that prevented evaluation."""

    result: PolicyContractResult | None = None
    gaps: tuple[ComparisonGap, ...] = ()

    @property
    def verdict(self) -> RoutingVerdict:
        """Return the evaluated verdict or undetermined when the side is unavailable."""
        return self.result.verdict if self.result is not None else RoutingVerdict.UNDETERMINED


@dataclass(frozen=True, slots=True)
class PolicyContractComparison:
    """Before and after outcomes for one queue policy contract."""

    contract: PolicyContract
    before: PolicyContractOutcome
    after: PolicyContractOutcome

    @property
    def indeterminate(self) -> bool:
        """Whether either capture leaves the contract verdict undetermined."""
        return RoutingVerdict.UNDETERMINED in (self.before.verdict, self.after.verdict)


@dataclass(frozen=True, slots=True)
class CaptureComparison:
    """Same-cluster changes to declarations, capacity, settings, and contract outcomes.

    Scope tuples name caller-declared vhost projections. A None scope denotes
    an input expected to cover the cluster. Contract comparisons are in caller
    order. Other rows use canonical identity, field, or edge order.
    """

    cluster_id: str
    before_vhosts: tuple[str, ...] | None
    after_vhosts: tuple[str, ...] | None
    vhosts: DeclarationComparison[str]
    queues: DeclarationComparison[NodeId]
    exchanges: DeclarationComparison[NodeId]
    shovels: DeclarationComparison[NodeId]
    regular_policies: DeclarationComparison[PolicyId]
    operator_policies: DeclarationComparison[PolicyId]
    bindings: BindingComparison
    policy_selections: PolicySelectionComparison
    routing_contracts: tuple[RoutingContractComparison, ...] = ()
    effective_queue_settings: QueueSettingsComparison = field(default_factory=QueueSettingsComparison)
    policy_contracts: tuple[PolicyContractComparison, ...] = ()
    permissions: PermissionComparison[VhostPermission] = field(default_factory=PermissionComparison)
    topic_permissions: PermissionComparison[VhostTopicPermission] = field(default_factory=PermissionComparison)
    permission_exposure: PermissionExposureComparison = field(default_factory=PermissionExposureComparison)
    vhost_capacity: VhostCapacityComparison = field(default_factory=VhostCapacityComparison)
