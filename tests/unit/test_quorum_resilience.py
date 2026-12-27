"""Offline quorum majority, placement, and scenario tests."""

import pickle
from dataclasses import FrozenInstanceError

import pytest
from tests.shared.parser_fixtures import _binding, _exchange, _observed_queue, _queue, _response

from rabbitmq_management_sdk import ClusterAuditor, TopologyAnalysisError, TopologyValidationError
from rabbitmq_management_sdk.topology import (
    ClusterTopology,
    ConfigurationStatus,
    NodeId,
    NodeKind,
    QueueNode,
    QuorumFailureScenario,
    QuorumNodeTag,
)

pytestmark = pytest.mark.unit


def _auditor(**placement: object) -> ClusterAuditor:
    definitions = _response(queues=[_queue("q", "v", **{"x-queue-type": "quorum"})])
    return ClusterAuditor(definitions, queues=[_observed_queue("q", "v", **placement)], exchanges=[])


def _placement_auditor(**placement: object) -> ClusterAuditor:
    declarations = _response(
        rabbitmq_version="4.4.2",
        queues=[_queue("q", "v", **{"x-queue-type": "quorum", "x-member-placement-tag": "az"})],
    )
    return ClusterAuditor(declarations, queues=[_observed_queue("q", "v", **placement)], exchanges=[])


@pytest.mark.parametrize("third_zone", ["west", "north"], ids=["2-plus-1", "1-plus-1-plus-1"])
def test_synthetic_tag_groups_reuse_original_majority_and_keep_scenarios_separate(third_zone: str) -> None:
    members = ("rabbit@a", "rabbit@b", "rabbit@c")
    a, b, c = members
    auditor = _placement_auditor(members=members[::-1], leader=a, online=(a, b))
    tags = [QuorumNodeTag(a, "az", "west"), QuorumNodeTag(b, "az", "east"), QuorumNodeTag(c, "az", third_zone)]
    scenario = QuorumFailureScenario(failed_domains=("west",))
    failure_domains = {a: "manual", b: "manual", c: "west"}
    result = auditor.quorum_resilience(node_tags=tags, failure_domains=failure_domains, scenarios=[scenario])
    assert (
        auditor.audit(node_tags=tags[::-1], failure_domains=failure_domains, scenarios=[scenario]).quorum_resilience
        == result
    )
    (queue,) = result.queues
    assert queue.member_placement_tag.value == "az" and queue.required_majority == 2
    observed = queue.placement_domains
    assert observed is not None and observed.unmapped_members == observed.conflicting_members == ()
    assert observed.evidence == tuple(tags)
    assert tuple(group.domain for group in observed.groups) == tuple(sorted({"east", "west", third_zone}))
    west = observed.groups[-1]
    assert west.members == ((a, c) if third_zone == "west" else (a,))
    assert west.member_count == (2 if third_zone == "west" else 1)
    assert west.leader == a and west.online_members == (a,) and west.online_member_count == 1
    assert west.remaining_member_count == (1 if third_zone == "west" else 2)
    assert west.remaining_online_count == 1
    assert west.loss.member_majority_after_failure is (third_zone != "west")
    assert west.loss.observed_online_majority_after_failure is False and west.loss.leader_failed is True
    assert result.scenarios[0].queues[0].failed_members == (c,)
    assert result.scenarios[0].queues[0].observed_online_majority_after_failure is True
    (scenario_only,) = auditor.quorum_resilience(failure_domains=failure_domains).queues
    assert scenario_only.placement_domains is not None
    assert scenario_only.placement_domains.groups == () and scenario_only.placement_domains.unmapped_members == members
    assert (
        ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology))).quorum_resilience(
            node_tags=tags, failure_domains=failure_domains, scenarios=[scenario]
        )
        == result
    )
    assert pickle.loads(pickle.dumps(result)) == result


def test_synthetic_tag_evidence_distinguishes_omission_null_conflict_and_unrelated_tags() -> None:
    a, b, c, d = (f"rabbit@{name}" for name in "abcd")
    auditor = _placement_auditor(members=(a, b, c, d), leader=b, online=(a, b, c))
    tags = [
        QuorumNodeTag(a, "az", "west"),
        QuorumNodeTag(a, "az", "west"),
        QuorumNodeTag(b, "az", "east"),
        QuorumNodeTag(b, "az", "west"),
        QuorumNodeTag(c, "az", None),
        QuorumNodeTag(d, "AZ", "west"),
        QuorumNodeTag(d.upper(), "az", "east"),
    ]
    (queue,) = auditor.quorum_resilience(node_tags=tags[::-1]).queues
    groups = queue.placement_domains
    assert groups is not None
    assert groups.unmapped_members == (b, c, d) and groups.conflicting_members == (b,)
    assert groups.evidence == (tags[0], tags[2], tags[3], tags[4])
    (west,) = groups.groups
    assert west.members == (a,) and west.online_members == (a,) and west.leader is None
    assert west.remaining_member_count is west.remaining_online_count is None
    assert west.loss.member_majority_after_failure is None
    assert west.loss.observed_online_majority_after_failure is False
    assert west.loss.leader_failed is None


@pytest.mark.parametrize("value", ["[redacted]", "[redacted 1]", "token=synthetic-marker"])
def test_opaque_tag_values_never_form_a_shared_failure_domain(value: str) -> None:
    members = ("a", "b", "c")
    auditor = _placement_auditor(members=members, online=members)
    tags = [QuorumNodeTag(member, "az", value) for member in members]
    report = auditor.audit(node_tags=tags)
    domains = report.quorum_resilience.queues[0].placement_domains
    assert domains is not None and domains.groups == () and domains.unmapped_members == members
    assert tuple(tag.broker for tag in domains.evidence) == members
    assert {tag.value for tag in domains.evidence} == {value if value.startswith("[") else "[redacted]"}
    assert "synthetic-marker" not in repr(report)
    assert b"synthetic-marker" not in pickle.dumps(report)


@pytest.mark.parametrize(
    ("zones", "expected"),
    [
        (("west", "west", None), False),
        (("west", "east", None), None),
        (("west", "east", "east", "east", None), True),
    ],
)
def test_partial_domains_can_decide_majorities_without_exact_counts(
    zones: tuple[str | None, ...], expected: bool | None
) -> None:
    members = tuple(f"rabbit@{index}" for index in range(len(zones)))
    auditor = _placement_auditor(members=members, online=members)
    tags = [QuorumNodeTag(member, "az", zone) for member, zone in zip(members, zones, strict=True)]
    report = auditor.quorum_resilience(
        node_tags=tags,
        failure_domains={tag.broker: tag.value for tag in tags if tag.value is not None},
        scenarios=[QuorumFailureScenario(failed_domains=("west",))],
    )
    domains = report.queues[0].placement_domains
    assert domains is not None and domains.unmapped_members == members[-1:]
    west = next(group for group in domains.groups if group.domain == "west")
    assert west.remaining_member_count is west.remaining_online_count is None
    assert west.loss == report.scenarios[0].queues[0]
    assert west.loss.observed_failure_margin_after_failure is None
    assert west.loss.member_majority_after_failure is expected
    assert west.loss.observed_online_majority_after_failure is expected
    assert pickle.loads(pickle.dumps(west.loss)).observed_online_majority_after_failure is expected


@pytest.mark.parametrize("members", [None, []], ids=["missing", "empty"])
def test_tags_and_online_nodes_do_not_establish_membership(members: list[str] | None) -> None:
    auditor = _placement_auditor(members=members, leader="a", online=["a"])
    (queue,) = auditor.quorum_resilience(node_tags=[QuorumNodeTag("a", "az", "west")]).queues
    assert queue.queue.replication_factor is queue.required_majority is None
    assert queue.queue.quorum_placement is not None and queue.queue.quorum_placement.leader == "a"
    assert queue.placement_domains is not None
    assert queue.placement_domains.groups == () and queue.placement_domains.unmapped_members is None


@pytest.mark.parametrize("online", [None, [], ["a", "b"]])
def test_unmapped_offline_member_leaves_only_configured_outcome_unknown(online: list[str] | None) -> None:
    auditor = _placement_auditor(members=("a", "b", "c"), online=online)
    tags = [QuorumNodeTag("a", "az", "west"), QuorumNodeTag("b", "az", "east")]
    (queue,) = auditor.quorum_resilience(node_tags=tags).queues
    assert queue.placement_domains is not None and queue.placement_domains.unmapped_members == ("c",)
    west = queue.placement_domains.groups[-1]
    assert west.loss.member_majority_after_failure is None and west.remaining_member_count is None
    if online is None:
        assert west.online_members is None and west.loss.observed_online_majority_after_failure is None
        assert west.remaining_online_count is None
    else:
        assert west.remaining_online_count == len(online) - len(west.online_members or ())
        assert west.loss.observed_online_majority_after_failure is False


def test_tags_are_not_inferred_for_a_manually_constructed_quorum_queue() -> None:
    node = QueueNode(NodeId("v", "q", NodeKind.QUEUE), "quorum", True, 3)
    (queue,) = (
        ClusterAuditor.from_topology(ClusterTopology(frozenset(), frozenset({node}), frozenset(), frozenset()))
        .audit(node_tags=[QuorumNodeTag("rabbit@a", "az", "west")], failure_domains={"rabbit@a": "west"})
        .quorum_resilience.queues
    )
    assert queue.required_majority == 2
    assert queue.member_placement_tag.status is ConfigurationStatus.UNKNOWN
    assert queue.placement_domains is None


@pytest.mark.parametrize(("size", "majority", "tolerance"), [(1, 1, 0), (2, 2, 0), (3, 2, 1), (4, 3, 1), (5, 3, 2)])
def test_group_size_and_member_failure_arithmetic(size: int, majority: int, tolerance: int) -> None:
    members = tuple(f"rabbit@{i}" for i in range(size))
    tolerated = QuorumFailureScenario(failed_nodes=members[:tolerance])
    too_many = QuorumFailureScenario(failed_nodes=members[: tolerance + 1])
    report = _auditor(members=members, leader=members[-1], online=members).quorum_resilience(
        scenarios=[too_many, tolerated]
    )

    (queue,) = report.queues
    assert queue.required_majority == majority
    assert queue.theoretical_failure_tolerance == tolerance
    assert queue.observed_failure_margin == tolerance
    assert queue.observed_online_majority is True
    for scenario, expected, margin in ((tolerated, True, 0), (too_many, False, -1)):
        result = next(item for item in report.scenarios if item.scenario == scenario)
        (impact,) = result.queues
        assert impact.failed_members == scenario.failed_nodes
        assert impact.member_majority_after_failure is expected
        assert impact.observed_online_majority_after_failure is expected
        assert impact.observed_failure_margin_after_failure == margin


@pytest.mark.parametrize(
    ("members", "online", "majority", "margin", "online_majority"),
    [
        (["a", "b", "c"], None, 2, None, None),
        (["a", "b", "c"], [], 2, -2, False),
        (["a", "b", "c"], ["b", "c"], 2, 0, True),
        (["a", "b", "c"], ["b"], 2, -1, False),
        (None, ["b", "c"], None, None, None),
        ([], [], None, None, None),
    ],
)
def test_partial_observations_distinguish_unknown_and_minority(
    members: list[str] | None,
    online: list[str] | None,
    majority: int | None,
    margin: int | None,
    online_majority: bool | None,
) -> None:
    report = _auditor(members=members, online=online).quorum_resilience(scenarios=[QuorumFailureScenario()])
    (queue,) = report.queues
    assert queue.required_majority == majority
    assert queue.observed_failure_margin == margin
    assert queue.observed_online_majority is online_majority
    assert queue.queue.quorum_placement is not None
    assert queue.queue.quorum_placement.members == (tuple(members) if members is not None else None)
    impact = report.scenarios[0].queues[0]
    assert impact.affected is False
    assert impact.observed_online_majority_after_failure is online_majority


def test_leader_failure_and_zone_loss_are_independent_of_message_routes() -> None:
    definitions = _response(
        queues=[_queue("q", vhost, **{"x-queue-type": "quorum"}) for vhost in ("b", "a")],
        exchanges=[_exchange("entry", "a")],
        bindings=[_binding("entry", "q", vhost="a")],
    )
    observations = [
        _observed_queue("q", "b", members=["rabbit@D", "rabbit@B", "rabbit@C"], leader="rabbit@D"),
        _observed_queue(
            "q", "a", members=["rabbit@C", "rabbit@A", "rabbit@B"], leader="rabbit@A", online=["rabbit@B", "rabbit@A"]
        ),
    ]
    auditor = ClusterAuditor(definitions, queues=observations, exchanges=[])
    definitions_only = ClusterAuditor(definitions)
    assert set(auditor.topology.nodes_by_id) == set(definitions_only.topology.nodes_by_id)
    assert auditor.topology.edges == definitions_only.topology.edges

    leader = QuorumFailureScenario(failed_nodes=("rabbit@A",))
    zone = QuorumFailureScenario(failed_domains=("zone-1",), failed_nodes=("rabbit@A", "rabbit@A"))
    domains = {"rabbit@D": "zone-3", "rabbit@C": "zone-2", "rabbit@B": "zone-1", "rabbit@A": "zone-1"}
    report = auditor.quorum_resilience(failure_domains=domains, scenarios=[zone, leader, zone])
    assert auditor.audit(failure_domains=domains, scenarios=[leader, zone]).quorum_resilience == report
    assert tuple(item.scenario for item in report.scenarios) == (leader, zone)

    qa, qb = (item.queue.id for item in report.queues)
    assert (qa.vhost, qb.vhost) == ("a", "b")
    assert [
        (broker.broker, broker.failure_domain, broker.member_queue_count, broker.leader_queue_count)
        for broker in report.brokers
    ] == [
        ("rabbit@A", "zone-1", 1, 1),
        ("rabbit@B", "zone-1", 2, 0),
        ("rabbit@C", "zone-2", 2, 0),
        ("rabbit@D", "zone-3", 1, 1),
    ]
    assert report.brokers[1].member_queues == (qa, qb)
    assert report.brokers[0].leader_queues == (qa,)

    leader_loss, zone_loss = report.scenarios
    assert leader_loss.affected_queues == (qa,)
    a, b = leader_loss.queues
    assert a.leader_failed is True
    assert a.member_majority_after_failure is True
    assert a.observed_online_majority_after_failure is False
    assert b.affected is b.leader_failed is False
    assert b.observed_online_majority_after_failure is None

    assert zone_loss.affected_queues == (qa, qb)
    a, b = zone_loss.queues
    assert a.failed_members == ("rabbit@A", "rabbit@B")
    assert a.member_majority_after_failure is False
    assert b.failed_members == ("rabbit@B",)
    assert b.member_majority_after_failure is True
    assert b.leader_failed is False

    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    reordered = ClusterAuditor(definitions, queues=observations[::-1], exchanges=[])
    for equivalent in (restored, reordered):
        assert equivalent.quorum_resilience(failure_domains=domains, scenarios=[zone, leader]) == report
    assert pickle.loads(pickle.dumps(report)) == report
    domains.clear()
    assert report.brokers[0].failure_domain == "zone-1"
    with pytest.raises(FrozenInstanceError):
        report.brokers[0].failure_domain = "other"  # type: ignore[misc]


def test_domain_loss_with_partial_mapping_preserves_unknown_assignments() -> None:
    auditor = _auditor(members=["rabbit@a", "rabbit@b", "rabbit@c"], leader="rabbit@c", online=["rabbit@a", "rabbit@b"])
    scenario = QuorumFailureScenario(failed_domains=("zone-1",))
    result = auditor.quorum_resilience(scenarios=[scenario]).scenarios[0]
    (impact,) = result.queues
    assert result.affected_queues == ()
    assert impact.affected is impact.leader_failed is impact.member_majority_after_failure is None
    assert impact.observed_online_majority_after_failure is None
    assert impact.failed_members == ()
    assert impact.unmapped_members == ("rabbit@a", "rabbit@b", "rabbit@c")

    domains = {"rabbit@a": "zone-1", "rabbit@b": "zone-2"}
    report = auditor.quorum_resilience(failure_domains=domains, scenarios=[scenario])
    assert report.brokers[-1].failure_domain is None
    (impact,) = report.scenarios[0].queues
    assert impact.affected is True
    assert impact.failed_members == ("rabbit@a",)
    assert impact.unmapped_members == ("rabbit@c",)
    assert impact.leader_failed is impact.member_majority_after_failure is None
    assert impact.observed_online_majority_after_failure is False

    combined = QuorumFailureScenario(failed_nodes=("rabbit@c",), failed_domains=("zone-1",))
    (impact,) = auditor.quorum_resilience(failure_domains=domains, scenarios=[combined]).scenarios[0].queues
    assert impact.failed_members == ("rabbit@a", "rabbit@c")
    assert impact.unmapped_members == ()
    assert impact.leader_failed is True
    assert impact.member_majority_after_failure is False


def test_partial_placement_can_report_leader_loss_without_group_size() -> None:
    scenario = QuorumFailureScenario(failed_nodes=("rabbit@b",))
    report = _auditor(leader="rabbit@b", online=["rabbit@a"]).quorum_resilience(scenarios=[scenario])
    (broker,) = report.brokers
    assert broker.member_queue_count == 0
    assert broker.leader_queue_count == 1
    (impact,) = report.scenarios[0].queues
    assert impact.leader_failed is impact.affected is True
    assert impact.failed_members is None
    assert impact.member_majority_after_failure is None
    assert impact.observed_online_majority_after_failure is None


def test_losing_an_already_offline_leader_preserves_the_reported_online_majority() -> None:
    auditor = _auditor(members=["a", "b", "c"], leader="a", online=["b", "c"])
    scenario = QuorumFailureScenario(failed_nodes=("a",))
    report = auditor.quorum_resilience(scenarios=[scenario])

    (impact,) = report.scenarios[0].queues
    assert impact.affected is impact.leader_failed is True
    assert impact.member_majority_after_failure is impact.observed_online_majority_after_failure is True
    assert impact.observed_failure_margin_after_failure == report.queues[0].observed_failure_margin == 0


def test_count_only_topology_can_calculate_theoretical_tolerance() -> None:
    queue = QueueNode(NodeId("v", "q", NodeKind.QUEUE), "quorum", True, replication_factor=5)
    auditor = ClusterAuditor.from_topology(
        ClusterTopology(exchanges=frozenset(), queues=frozenset({queue}), shovels=frozenset(), edges=frozenset())
    )
    report = auditor.quorum_resilience(scenarios=[QuorumFailureScenario(failed_nodes=("rabbit@a",))])
    (result,) = report.queues
    assert (result.required_majority, result.theoretical_failure_tolerance) == (3, 2)
    assert result.observed_online_majority is result.observed_failure_margin is None
    assert report.brokers == ()
    (impact,) = report.scenarios[0].queues
    assert impact.affected is impact.leader_failed is impact.member_majority_after_failure is None


@pytest.mark.parametrize(
    "options",
    [
        {"failure_domains": []},
        {"failure_domains": {"": "zone"}},
        {"failure_domains": {"rabbit@a": None}},
        {"scenarios": [()]},
    ],
)
def test_invalid_analysis_inputs_are_rejected_even_when_no_queues(options: dict[str, object]) -> None:
    with pytest.raises(TopologyAnalysisError):
        ClusterAuditor(_response()).quorum_resilience(**options)  # type: ignore[arg-type]


def test_failure_scenario_rejects_empty_node_name() -> None:
    with pytest.raises(TopologyValidationError, match="failed_nodes"):
        QuorumFailureScenario(failed_nodes=("",))
