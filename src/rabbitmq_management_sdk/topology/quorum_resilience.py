"""Calculate quorum placement and failure exposure from captured queue records."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from rabbitmq_management_sdk._capture_text import _is_opaque_capture_text, _redact_credential_text
from rabbitmq_management_sdk.exceptions import TopologyAnalysisError, TopologyValidationError
from rabbitmq_management_sdk.topology.models import ConfigurationStatus, ConfigurationValue, QueueNode, QuorumPlacement
from rabbitmq_management_sdk.topology.ordering import node_sort_key

if TYPE_CHECKING:
    from rabbitmq_management_sdk.topology.models import ClusterTopology, NodeId


@dataclass(frozen=True, slots=True)
class QuorumNodeTag:
    """One offline observation of a broker's value for an exact tag key."""

    broker: str
    key: str
    value: str | None

    def __post_init__(self) -> None:
        if any(not isinstance(text, str) or not text for text in (self.broker, self.key)):
            raise TopologyValidationError("QuorumNodeTag broker and key must be nonempty strings")
        if self.value is not None and (not isinstance(self.value, str) or not self.value):
            raise TopologyValidationError("QuorumNodeTag.value must be a nonempty string or None")
        object.__setattr__(self, "key", _redact_credential_text(self.key))
        if self.value is not None:
            object.__setattr__(self, "value", _redact_credential_text(self.value))


@dataclass(frozen=True, slots=True)
class QuorumQueueResilience:
    """Majority and failure margin for one captured quorum group."""

    queue: QueueNode
    placement_domains: QuorumPlacementDomains | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.queue, QueueNode) or self.queue.queue_type != "quorum":
            raise TopologyValidationError("QuorumQueueResilience.queue must be a quorum QueueNode")
        if self.placement_domains is not None and not isinstance(self.placement_domains, QuorumPlacementDomains):
            raise TopologyValidationError(
                "QuorumQueueResilience.placement_domains must be QuorumPlacementDomains or None"
            )

    @property
    def member_placement_tag(self) -> ConfigurationValue[str]:
        """Return current placement intent, independent of member locations."""
        return self.queue.quorum_member_placement_tag or ConfigurationValue()

    @property
    def required_majority(self) -> int | None:
        """Return the minimum number of members needed for a majority."""
        count = self.queue.replication_factor
        return None if count is None else count // 2 + 1

    @property
    def theoretical_failure_tolerance(self) -> int | None:
        """Return how many members could be lost if all were initially online."""
        count = self.queue.replication_factor
        return None if count is None else (count - 1) // 2

    @property
    def observed_failure_margin(self) -> int | None:
        """Return the reported online count minus the required majority."""
        placement = self.queue.quorum_placement
        majority = self.required_majority
        if placement is None or placement.online_members is None or majority is None:
            return None
        return len(placement.online_members) - majority

    @property
    def observed_online_majority(self) -> bool | None:
        """Return whether the capture reports at least the required majority."""
        margin = self.observed_failure_margin
        return None if margin is None else margin >= 0


@dataclass(frozen=True, slots=True)
class QuorumBrokerConcentration:
    """Known quorum member and leader placements on a single broker."""

    broker: str
    failure_domain: str | None
    member_queues: tuple[NodeId, ...]
    leader_queues: tuple[NodeId, ...]

    @property
    def member_queue_count(self) -> int:
        return len(self.member_queues)

    @property
    def leader_queue_count(self) -> int:
        return len(self.leader_queues)


@dataclass(frozen=True, slots=True)
class QuorumFailureScenario:
    """Simultaneous failure of explicit broker nodes and caller-defined domains."""

    failed_nodes: tuple[str, ...] = ()
    failed_domains: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field_name, names in (("failed_nodes", self.failed_nodes), ("failed_domains", self.failed_domains)):
            if not isinstance(names, tuple) or any(not isinstance(name, str) or not name for name in names):
                raise TopologyValidationError(f"QuorumFailureScenario.{field_name} must be a tuple of nonempty strings")
            object.__setattr__(self, field_name, tuple(sorted(set(names))))


@dataclass(frozen=True, slots=True)
class QuorumQueueFailureImpact:
    """Scenario impact on one captured group, using its original majority."""

    queue: NodeId
    affected: bool | None
    leader_failed: bool | None
    failed_members: tuple[str, ...] | None
    unmapped_members: tuple[str, ...] | None
    member_majority_after_failure: bool | None
    observed_failure_margin_after_failure: int | None
    observed_online_majority_after_failure: bool | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        """An exact margin always determines the online majority."""
        if (margin := self.observed_failure_margin_after_failure) is not None:
            object.__setattr__(self, "observed_online_majority_after_failure", margin >= 0)


@dataclass(frozen=True, slots=True)
class QuorumPlacementDomain:
    """Known members sharing a value for the current placement tag key."""

    domain: str
    members: tuple[str, ...]
    leader: str | None
    online_members: tuple[str, ...] | None
    loss: QuorumQueueFailureImpact
    remaining_member_count: int | None
    remaining_online_count: int | None

    @property
    def member_count(self) -> int:
        return len(self.members)

    @property
    def online_member_count(self) -> int | None:
        return None if self.online_members is None else len(self.online_members)


@dataclass(frozen=True, slots=True)
class QuorumPlacementDomains:
    """A queue's member groups and offline node-tag evidence for the selected key."""

    groups: tuple[QuorumPlacementDomain, ...] = ()
    unmapped_members: tuple[str, ...] | None = None
    conflicting_members: tuple[str, ...] = ()
    evidence: tuple[QuorumNodeTag, ...] = ()


@dataclass(frozen=True, slots=True)
class QuorumFailureScenarioResult:
    """Effects of a scenario on all declared quorum queues."""

    scenario: QuorumFailureScenario
    queues: tuple[QuorumQueueFailureImpact, ...]

    @property
    def affected_queues(self) -> tuple[NodeId, ...]:
        """Return queues with at least one confirmed affected replica."""
        return tuple(impact.queue for impact in self.queues if impact.affected is True)


@dataclass(frozen=True, slots=True)
class QuorumResilienceReport:
    """Immutable queue, broker, and explicit failure-scenario results."""

    queues: tuple[QuorumQueueResilience, ...] = ()
    brokers: tuple[QuorumBrokerConcentration, ...] = ()
    scenarios: tuple[QuorumFailureScenarioResult, ...] = ()


def _broker_concentration(
    queues: tuple[QuorumQueueResilience, ...], domains: Mapping[str, str]
) -> tuple[QuorumBrokerConcentration, ...]:
    members: defaultdict[str, list[NodeId]] = defaultdict(list)
    leaders: defaultdict[str, list[NodeId]] = defaultdict(list)
    for result in queues:
        queue = result.queue
        if (placement := queue.quorum_placement) is None:
            continue
        for broker in placement.members or ():
            members[broker].append(queue.id)
        if placement.leader is not None:
            leaders[placement.leader].append(queue.id)
    return tuple(
        QuorumBrokerConcentration(broker, domains.get(broker), tuple(members[broker]), tuple(leaders[broker]))
        for broker in sorted(members.keys() | leaders.keys())
    )


def _surviving_majority(survivors: int, unmapped: int, majority: int) -> bool | None:
    """Resolve a verdict when every possible assignment gives the same answer."""
    if survivors >= majority:
        return True
    if survivors + unmapped < majority:
        return False
    return None


def _queue_failure_impact(
    result: QuorumQueueResilience,
    failed_brokers: set[str],
    failed_domains: frozenset[str],
    domains: Mapping[str, str],
) -> QuorumQueueFailureImpact:
    placement = result.queue.quorum_placement or QuorumPlacement()
    has_failures = bool(failed_brokers or failed_domains)

    def failure(broker: str) -> bool | None:
        if broker in failed_brokers:
            return True
        if failed_domains and broker not in domains:
            return None
        return False

    leader_failed = failure(placement.leader) if placement.leader is not None else (None if has_failures else False)
    member_failures = {broker: failure(broker) for broker in placement.members or ()}
    failed_members = tuple(broker for broker, failed in member_failures.items() if failed is True)
    unmapped_members = tuple(broker for broker, failed in member_failures.items() if failed is None)
    online_failures = tuple(failure(broker) for broker in placement.online_members or ())

    affected: bool | None = False
    if failed_members or leader_failed or True in online_failures:
        affected = True
    elif has_failures and (not placement.members or unmapped_members):
        affected = None

    majority = result.required_majority
    member_majority = None
    online_margin = None
    online_majority = None
    if majority is not None:
        if not has_failures:
            member_majority = True
        elif placement.members:
            survivors = len(placement.members) - len(failed_members) - len(unmapped_members)
            member_majority = _surviving_majority(survivors, len(unmapped_members), majority)
        if placement.online_members is not None:
            online_survivors = online_failures.count(False)
            if None in online_failures:
                online_majority = _surviving_majority(online_survivors, online_failures.count(None), majority)
            else:
                online_margin = online_survivors - majority

    return QuorumQueueFailureImpact(
        queue=result.queue.id,
        affected=affected,
        leader_failed=leader_failed,
        failed_members=failed_members if placement.members else None,
        unmapped_members=unmapped_members if placement.members else None,
        member_majority_after_failure=member_majority,
        observed_failure_margin_after_failure=online_margin,
        observed_online_majority_after_failure=online_majority,
    )


def _failure_domain_map(failure_domains: Mapping[str, str] | None) -> dict[str, str]:
    domains: dict[str, str] = {}
    if failure_domains is not None:
        if not isinstance(failure_domains, Mapping):
            raise TopologyAnalysisError("failure_domains must be a mapping from broker names to domain names")
        domains = dict(failure_domains)
        if any(not isinstance(name, str) or not name for item in domains.items() for name in item):
            raise TopologyAnalysisError("failure_domains must map nonempty broker names to nonempty domain names")
    return domains


def _failure_scenarios(scenarios: Collection[QuorumFailureScenario]) -> tuple[QuorumFailureScenario, ...]:
    if (
        not isinstance(scenarios, Collection)
        or isinstance(scenarios, (str, bytes))
        or any(not isinstance(scenario, QuorumFailureScenario) for scenario in scenarios)
    ):
        raise TopologyAnalysisError("scenarios must be a collection of QuorumFailureScenario values")
    return tuple(sorted(set(scenarios), key=lambda item: (item.failed_nodes, item.failed_domains)))


def _node_tag_values(node_tags: Collection[QuorumNodeTag]) -> dict[tuple[str, str], set[str | None]]:
    if (
        not isinstance(node_tags, Collection)
        or isinstance(node_tags, (str, bytes))
        or any(not isinstance(tag, QuorumNodeTag) for tag in node_tags)
    ):
        raise TopologyAnalysisError("node_tags must be a collection of QuorumNodeTag values")
    values: defaultdict[tuple[str, str], set[str | None]] = defaultdict(set)
    for tag in node_tags:
        values[tag.broker, tag.key].add(tag.value)
    return dict(values)


def _placement_domains(
    queue: QuorumQueueResilience, tags: Mapping[tuple[str, str], set[str | None]]
) -> QuorumPlacementDomains | None:
    setting = queue.member_placement_tag
    if queue.queue.quorum_member_placement_tag is None or setting.status == ConfigurationStatus.NOT_APPLICABLE:
        return None
    placement = queue.queue.quorum_placement
    if placement is None or not placement.members:
        return QuorumPlacementDomains()
    if (key := setting.value) is None:
        return QuorumPlacementDomains(unmapped_members=placement.members)

    domains: dict[str, str] = {}
    groups: defaultdict[str, list[str]] = defaultdict(list)
    conflicts = []
    evidence: list[QuorumNodeTag] = []
    for broker in placement.members:
        if (values := tags.get((broker, key))) is None:
            continue
        evidence.extend(QuorumNodeTag(broker, key, value) for value in sorted(values, key=lambda value: value or ""))
        if len(values) != 1:
            conflicts.append(broker)
        elif (value := next(iter(values))) is not None and not _is_opaque_capture_text(value):
            domains[broker] = value
            groups[value].append(broker)

    online = None if placement.online_members is None else frozenset(placement.online_members)
    unmapped = tuple(broker for broker in placement.members if broker not in domains)
    majority = queue.required_majority
    results = []
    for domain, members in sorted(groups.items()):
        loss = _queue_failure_impact(queue, set(members), frozenset({domain}), domains)
        margin = loss.observed_failure_margin_after_failure
        results.append(
            QuorumPlacementDomain(
                domain=domain,
                members=tuple(members),
                leader=placement.leader if placement.leader in members else None,
                online_members=None if online is None else tuple(member for member in members if member in online),
                loss=loss,
                remaining_member_count=None if unmapped else len(placement.members) - len(members),
                remaining_online_count=None if margin is None or majority is None else margin + majority,
            )
        )
    return QuorumPlacementDomains(tuple(results), unmapped, tuple(conflicts), tuple(evidence))


def quorum_resilience(
    topology: ClusterTopology,
    *,
    failure_domains: Mapping[str, str] | None = None,
    scenarios: Collection[QuorumFailureScenario] = (),
    node_tags: Collection[QuorumNodeTag] = (),
) -> QuorumResilienceReport:
    """Summarize captured placement and evaluate the explicitly supplied losses."""
    domains = _failure_domain_map(failure_domains)
    normalized_scenarios = _failure_scenarios(scenarios)
    tag_values = _node_tag_values(node_tags)

    queues = tuple(
        QuorumQueueResilience(queue)
        for queue in sorted(topology.queues, key=lambda queue: node_sort_key(queue.id))
        if queue.queue_type == "quorum"
    )
    results = []
    for scenario in normalized_scenarios:
        failed_domains = frozenset(scenario.failed_domains)
        failed_brokers = set(scenario.failed_nodes)
        failed_brokers.update(broker for broker, domain in domains.items() if domain in failed_domains)
        impacts = tuple(_queue_failure_impact(queue, failed_brokers, failed_domains, domains) for queue in queues)
        results.append(QuorumFailureScenarioResult(scenario, impacts))
    grouped = tuple(replace(queue, placement_domains=_placement_domains(queue, tag_values)) for queue in queues)
    return QuorumResilienceReport(grouped, _broker_concentration(queues, domains), tuple(results))
