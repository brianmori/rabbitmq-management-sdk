"""Exercise the public comparison with captured declarations and observations."""

from __future__ import annotations

import pickle
from dataclasses import FrozenInstanceError
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from tests.shared.parser_fixtures import _binding, _exchange, _observed_queue, _policy, _queue, _response, _vhost

from rabbitmq_management_sdk import ClusterAuditor, TopologyAnalysisError, TopologyValidationError, compare_captures
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import (
    BindingComparison,
    CaptureComparison,
    ClusterTopology,
    ComparisonEvidence,
    ComparisonGap,
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    ConfigurationValue,
    ManagementTagChange,
    NodeId,
    NodeKind,
    PermissionChange,
    PermissionComparison,
    PermissionExposureComparison,
    PermissionFieldChange,
    PermissionId,
    PolicyCondition,
    PolicyContract,
    PolicyId,
    PolicyKind,
    PolicySelection,
    PolicySelectionStatus,
    QueueNode,
    QuorumFailureDomainChange,
    QuorumFailureScenario,
    QuorumNodeTag,
    QuorumQueueDeclarationChange,
    QuorumResilienceComparison,
    QuorumResilienceComparisonRequest,
    RoutingCondition,
    RoutingContract,
    RoutingIssue,
    RoutingUncertainty,
    RoutingVerdict,
    StreamConfigurationEvidenceComparison,
    StreamInitialOffset,
    StreamSegmentSize,
    VhostCapacity,
    VhostCapacityComparison,
    VhostLimit,
    VhostLimitStatus,
    VhostPermission,
    VhostTopicPermission,
    edge_sort_key,
)

if TYPE_CHECKING:
    from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse

pytestmark = pytest.mark.unit

_CLUSTER = "rabbitmq-cluster-id-example"
_VHOST = "orders"
_ZONES = {"a": "zone-1", "b": "zone-2", "c": "zone-3", "d": "zone-1"}
_ZONE_LOSS = QuorumFailureScenario(failed_domains=("zone-1",))


def _capture(cluster_id: str | None = _CLUSTER, **sections: object) -> ClusterDefinitionsResponse:
    defaults: dict[str, object] = {
        "global_parameters": [{"name": "cluster_name", "value": "orders-broker"}],
        "vhosts": [_vhost(_VHOST)],
        "queues": [_queue("worker", _VHOST), _queue("archive", _VHOST)],
        "exchanges": [_exchange("events", _VHOST)],
        "bindings": [_binding("events", "worker", vhost=_VHOST), _binding("events", "archive", "log", vhost=_VHOST)],
    }
    if cluster_id is not None:
        defaults["global_parameters"] = [{"name": "internal_cluster_id", "value": cluster_id}]
    defaults.update(sections)
    return _response(**defaults)


def _contract(cluster_id: str | None = None) -> RoutingContract:
    return RoutingContract(
        "Worker receives the empty key",
        NodeId(_VHOST, "events", NodeKind.EXCHANGE, cluster_id),
        "",
        (RoutingCondition.exactly({NodeId(_VHOST, "worker", NodeKind.QUEUE, cluster_id)}),),
    )


def _worker_observation(**fields: object) -> QueueResponse:
    return _observed_queue("worker", _VHOST, type="classic", arguments={"x-queue-type": "classic"}, **fields)


def _quorum_capture(*observations: QueueResponse, cluster_id: str | None = _CLUSTER) -> ClusterAuditor:
    return ClusterAuditor(
        _capture(
            cluster_id,
            queues=[_queue(row.name, row.vhost, **{"x-queue-type": "quorum"}) for row in observations],
            exchanges=[],
            bindings=[],
        ),
        queues=observations,
        exchanges=[],
    )


def test_compare_quorum_member_move_with_unchanged_declarations() -> None:
    before, after = (
        _quorum_capture(_observed_queue("worker", _VHOST, members=members, online=members, leader="a"))
        for members in (("a", "b", "c"), ("a", "b", "d"))
    )

    request = QuorumResilienceComparisonRequest(
        scenarios=[_ZONE_LOSS], before_failure_domains=_ZONES, after_failure_domains=_ZONES
    )
    result = compare_captures(before, after, quorum_resilience=request)
    unchanged = before.compare(before, quorum_resilience=request)

    assert result.queues == unchanged.queues
    assert result != unchanged
    assert result == before.compare(after, quorum_resilience=request)
    report = result.quorum_resilience
    assert report is not None and unchanged.quorum_resilience is not None
    assert not report.indeterminate
    assert not unchanged.quorum_resilience.queues
    assert not unchanged.quorum_resilience.scenarios[0].queues
    assert report.failure_domains == ()
    (queue,) = report.queues
    assert queue.queue == NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER)
    assert queue.fields.changed == ("members", "online_members")
    assert queue.members_joined == ("d",)
    assert queue.members_left == ("c",)
    assert queue.before is not None and queue.after is not None
    assert queue.before.required_majority == queue.after.required_majority == 2
    assert queue.before.observed_failure_margin == queue.after.observed_failure_margin == 1
    (scenario,) = report.scenarios
    assert scenario.scenario == _ZONE_LOSS
    (impact,) = scenario.queues
    assert impact.queue == queue.queue
    assert impact.before is not None and impact.after is not None
    assert impact.before.leader_failed is impact.after.leader_failed is True
    assert impact.before.failed_members == ("a",)
    assert impact.after.failed_members == ("a", "d")
    assert impact.before.unmapped_members == impact.after.unmapped_members == ()
    assert impact.before.member_majority_after_failure is True
    assert impact.after.member_majority_after_failure is False
    assert impact.before.observed_failure_margin_after_failure == 0
    assert impact.after.observed_failure_margin_after_failure == -1
    assert impact.member_majority_lost and impact.observed_online_majority_lost

    reverse = after.compare(before, quorum_resilience=request).quorum_resilience
    assert reverse is not None
    assert reverse.queues[0].members_joined == queue.members_left
    assert reverse.queues[0].members_left == queue.members_joined
    (reversed_impact,) = reverse.scenarios[0].queues
    assert (reversed_impact.before, reversed_impact.after) == (impact.after, impact.before)
    assert not reversed_impact.member_majority_lost and not reversed_impact.observed_online_majority_lost


def test_placement_policy_change_keeps_quorum_comparison_and_member_locations_independent() -> None:
    members = ("a", "b", "c")

    def auditor(key: str) -> ClusterAuditor:
        return ClusterAuditor(
            _capture(
                rabbitmq_version="4.4.2",
                queues=[_queue("worker", _VHOST, **{"x-queue-type": "quorum"})],
                exchanges=[],
                bindings=[],
                policies=[
                    _policy(
                        "placement",
                        "^worker$",
                        "quorum_queues",
                        1,
                        vhost=_VHOST,
                        definition={"member-placement-tag": key},
                    )
                ],
            ),
            queues=[
                _observed_queue(
                    "worker",
                    _VHOST,
                    members=members,
                    leader="a",
                    online=members,
                    policy="placement",
                    operator_policy=None,
                )
            ],
            exchanges=[],
        )

    before, after = auditor("az"), auditor("rack")
    tags = [
        QuorumNodeTag(node, key, value)
        for key, domains in (("az", ("west", "west", "east")), ("rack", ("r1", "r2", "r3")))
        for node, value in zip(members, domains, strict=True)
    ]
    (old,) = before.quorum_resilience(node_tags=tags).queues
    (new,) = after.quorum_resilience(node_tags=tags).queues
    assert old.member_placement_tag.value == "az" and new.member_placement_tag.value == "rack"
    assert old.queue.quorum_placement == new.queue.quorum_placement
    assert old.queue.replication_factor == new.queue.replication_factor == 3
    assert old.placement_domains is not None and new.placement_domains is not None
    assert sorted(group.member_count for group in old.placement_domains.groups) == [1, 2]
    assert [group.member_count for group in new.placement_domains.groups] == [1, 1, 1]
    assert before.topology.all_node_ids == after.topology.all_node_ids and before.topology.edges == after.topology.edges
    assert before.structural_cycles() == after.structural_cycles()

    request = QuorumResilienceComparisonRequest(
        scenarios=[_ZONE_LOSS], before_failure_domains=_ZONES, after_failure_domains=_ZONES
    )
    comparison = compare_captures(before, after, quorum_resilience=request).quorum_resilience
    assert comparison is not None and comparison.queues == () and comparison.failure_domains == ()
    (scenario,) = comparison.scenarios
    assert scenario.queues == ()


def test_compare_quorum_failure_domain_edit_independently_of_placement() -> None:
    members = ("a", "b", "c")
    auditor = _quorum_capture(_observed_queue("worker", _VHOST, members=members, online=members, leader="a"))
    after_zones = {**_ZONES, "b": "zone-1", "d": "unused-zone"}
    request = QuorumResilienceComparisonRequest(
        scenarios=[_ZONE_LOSS], before_failure_domains=_ZONES, after_failure_domains=after_zones
    )
    after_zones.clear()

    result = auditor.compare(auditor, quorum_resilience=request).quorum_resilience

    assert result is not None and result.queues == ()
    assert result.failure_domains == (QuorumFailureDomainChange("b", "zone-2", "zone-1"),)
    (impact,) = result.scenarios[0].queues
    assert impact.before is not None and impact.after is not None
    assert impact.before.failed_members == ("a",)
    assert impact.after.failed_members == ("a", "b")
    assert impact.member_majority_lost and impact.observed_online_majority_lost


def test_partial_domain_comparison_reports_definite_majority_loss_without_a_margin() -> None:
    members = ("a", "b", "c", "d", "e")
    auditor = _quorum_capture(_observed_queue("worker", _VHOST, members=members, online=members))
    request = QuorumResilienceComparisonRequest(
        scenarios=[_ZONE_LOSS],
        before_failure_domains={**_ZONES, "d": "zone-2"},
        after_failure_domains={**_ZONES, "b": "zone-1"},
    )
    result = auditor.compare(auditor, quorum_resilience=request).quorum_resilience
    assert result is not None
    (impact,) = result.scenarios[0].queues
    assert impact.member_majority_lost and impact.observed_online_majority_lost
    assert "observed_failure_margin_after_failure" in impact.fields.unavailable


def test_quorum_resilience_comparison_only_evaluates_an_explicit_request() -> None:
    before = ClusterAuditor(_capture(queues=[]))
    after = ClusterAuditor(_capture(queues=[]))
    with patch.object(
        ClusterAuditor, "quorum_resilience", autospec=True, side_effect=ClusterAuditor.quorum_resilience
    ) as evaluate:
        assert before.compare(after).quorum_resilience is None
        assert compare_captures(before, after).quorum_resilience is None
        evaluate.assert_not_called()

        request = QuorumResilienceComparisonRequest()
        assert before.compare(after, quorum_resilience=request).quorum_resilience == QuorumResilienceComparison()
        assert [call.args for call in evaluate.call_args_list] == [(before,), (after,)]
        assert all(call.kwargs["scenarios"] == () for call in evaluate.call_args_list)


def test_compare_quorum_leader_only_with_placement_request() -> None:
    members = ("a", "b", "c")
    before, after = (
        _quorum_capture(_observed_queue("worker", _VHOST, members=members, online=members, leader=leader))
        for leader in ("a", "b")
    )

    result = before.compare(after, quorum_resilience=QuorumResilienceComparisonRequest()).quorum_resilience

    assert result is not None
    assert result.scenarios == ()
    (queue,) = result.queues
    assert queue.members_left == queue.members_joined == ()
    assert queue.fields.changed == ("leader",)
    assert queue.before is not None and queue.after is not None
    assert (queue.before.placement.leader, queue.after.placement.leader) == ("a", "b")


def test_quorum_comparison_keeps_empty_online_evidence_separate_from_omission() -> None:
    members = ("a", "b", "c")
    before = _quorum_capture(_observed_queue("worker", _VHOST, members=members, online=[], leader="a"))
    after = _quorum_capture(_observed_queue("worker", _VHOST, members=members))
    request = QuorumResilienceComparisonRequest(scenarios=[QuorumFailureScenario(failed_nodes=("a",))])

    result = before.compare(after, quorum_resilience=request).quorum_resilience
    reverse = after.compare(before, quorum_resilience=request).quorum_resilience

    assert result is not None and reverse is not None
    assert result.indeterminate and reverse.indeterminate
    (queue,) = result.queues
    assert queue.fields.lost == ("online_members", "leader", "observed_failure_margin")
    assert queue.fields.changed == queue.fields.gained == ()
    assert reverse.queues[0].fields.gained == queue.fields.lost
    assert queue.before is not None and queue.after is not None
    assert queue.before.placement.online_members == ()
    assert queue.after.placement.online_members is None
    assert queue.before.observed_failure_margin == -2
    assert queue.after.observed_failure_margin is None

    (impact,) = result.scenarios[0].queues
    assert impact.before is not None and impact.after is not None
    assert impact.before.leader_failed is True and impact.after.leader_failed is None
    assert impact.before.failed_members == impact.after.failed_members == ("a",)
    assert impact.before.member_majority_after_failure is impact.after.member_majority_after_failure is True
    assert impact.fields.lost == (
        "leader_failed",
        "observed_online_majority_after_failure",
        "observed_failure_margin_after_failure",
    )
    assert not impact.member_majority_lost and not impact.observed_online_majority_lost


def test_quorum_comparison_uses_unresolved_scenario_rows() -> None:
    members = ("a", "b", "c")
    auditor = _quorum_capture(_observed_queue("worker", _VHOST, members=members, online=members, leader="a"))
    request = QuorumResilienceComparisonRequest(scenarios=[_ZONE_LOSS], after_failure_domains={"b": "zone-2"})
    result = auditor.compare(auditor, quorum_resilience=request).quorum_resilience

    assert result is not None and result.queues == ()
    (impact,) = result.scenarios[0].queues
    assert impact.before is not None and impact.after is not None
    assert impact.before.affected is impact.after.affected is None
    assert impact.before.unmapped_members == ("a", "b", "c")
    assert impact.after.unmapped_members == ("a", "c")
    assert impact.fields.changed == ("unmapped_members",)
    assert "member_majority_after_failure" in impact.fields.unavailable
    assert not impact.member_majority_lost


def test_quorum_comparison_preserves_leader_loss_when_membership_evidence_is_lost() -> None:
    old = _quorum_capture(
        _observed_queue("worker", _VHOST, members=["a", "b", "c"], leader="a", online=["a", "b", "c"])
    )
    new = _quorum_capture(_observed_queue("worker", _VHOST, members=[], leader="a", online=["a", "b"]))
    request = QuorumResilienceComparisonRequest(
        scenarios=[_ZONE_LOSS], before_failure_domains=_ZONES, after_failure_domains={"a": "zone-1"}
    )

    result = old.compare(new, quorum_resilience=request).quorum_resilience

    assert result is not None
    (queue,) = result.queues
    assert queue.members_left is queue.members_joined is None
    assert queue.fields.changed == ("online_members",)
    assert queue.fields.lost == ("members", "required_majority", "observed_failure_margin")
    assert queue.after is not None and queue.after.placement.members == ()
    (impact,) = result.scenarios[0].queues
    assert impact.after is not None
    assert impact.after.leader_failed is impact.after.affected is True
    assert impact.after.failed_members is impact.after.unmapped_members is None
    assert impact.after.member_majority_after_failure is impact.after.observed_failure_margin_after_failure is None
    assert "member_majority_after_failure" in impact.fields.lost
    assert not impact.member_majority_lost and not impact.observed_online_majority_lost


def test_quorum_comparison_matches_full_queue_ids_and_deduplicates_overlapping_scenarios() -> None:
    def observations(moved: str, other_leader: str) -> tuple[QueueResponse, QueueResponse]:
        return (
            _observed_queue("worker", "z", members=["c", "b", "a"], leader=other_leader, online=["a", "b", "c"]),
            _observed_queue("worker", "a", members=["a", "b", moved], leader="a", online=["a", "b", moved]),
        )

    before_rows, after_rows = observations("c", "a"), observations("d", "b")
    before, after = _quorum_capture(*before_rows), _quorum_capture(*after_rows)
    overlapping = QuorumFailureScenario(failed_nodes=("a", "a"), failed_domains=("zone-1",))
    scenarios = [overlapping, _ZONE_LOSS, overlapping, _ZONE_LOSS]
    request = QuorumResilienceComparisonRequest(
        scenarios=scenarios, before_failure_domains=_ZONES, after_failure_domains=_ZONES
    )
    reordered_request = QuorumResilienceComparisonRequest(
        scenarios=scenarios[::-1], before_failure_domains=dict(reversed(_ZONES.items())), after_failure_domains=_ZONES
    )

    result = before.compare(after, quorum_resilience=request).quorum_resilience
    reordered = (
        _quorum_capture(*before_rows[::-1])
        .compare(_quorum_capture(*after_rows[::-1]), quorum_resilience=reordered_request)
        .quorum_resilience
    )

    assert result is not None and result == reordered
    assert [row.queue.vhost for row in result.queues] == ["a", "z"]
    assert [row.fields.changed for row in result.queues] == [("members", "online_members"), ("leader",)]
    assert [row.scenario for row in result.scenarios] == [_ZONE_LOSS, overlapping]
    for scenario in result.scenarios:
        moved, leader_moved = scenario.queues
        assert moved.queue.vhost == "a" and leader_moved.queue.vhost == "z"
        assert moved.before is not None and moved.after is not None
        assert moved.before.failed_members == ("a",)
        assert moved.after.failed_members == ("a", "d")
        assert moved.member_majority_lost
        assert leader_moved.fields.changed == ("leader_failed",)
        assert not leader_moved.member_majority_lost


def test_quorum_comparison_uses_declarations_for_presence_and_type_changes() -> None:
    def capture(types: dict[str, str]) -> ClusterAuditor:
        return ClusterAuditor(
            _capture(
                queues=[_queue(name, _VHOST, **{"x-queue-type": kind}) for name, kind in types.items()], bindings=[]
            ),
            queues=[
                _observed_queue(name, _VHOST, members=["a"], leader="a", online=["a"])
                for name, kind in types.items()
                if kind == "quorum"
            ],
            exchanges=[],
        )

    before = capture({"converted": "quorum", "removed": "quorum", "upgraded": "classic"})
    after = capture({"converted": "classic", "added": "quorum", "upgraded": "quorum"})
    request = QuorumResilienceComparisonRequest(scenarios=[QuorumFailureScenario(failed_nodes=("a",))])
    result = before.compare(after, quorum_resilience=request)

    assert result.quorum_resilience is not None
    added, converted, removed, upgraded = result.quorum_resilience.queues
    assert result.queues.added == (added.queue,) and result.queues.removed == (removed.queue,)
    assert added.declaration == QuorumQueueDeclarationChange(None, "quorum")
    assert removed.declaration == QuorumQueueDeclarationChange("quorum", None)
    assert converted.declaration == QuorumQueueDeclarationChange("quorum", "classic")
    assert upgraded.declaration == QuorumQueueDeclarationChange("classic", "quorum")
    assert added.declaration.kind == "added" and removed.declaration.kind == "removed"
    assert converted.declaration.kind == upgraded.declaration.kind == "type_changed"
    assert added.before is converted.after is removed.after is upgraded.before is None
    assert all(not row.member_majority_lost for row in result.quorum_resilience.scenarios[0].queues)

    replayed = ClusterAuditor.from_topology(after.topology)
    topology_only = before.compare(replayed, quorum_resilience=request).quorum_resilience
    assert topology_only is not None
    assert topology_only.evidence.after == (ComparisonGap.DEFINITIONS_NOT_CAPTURED,)
    assert all(row.declaration is None for row in topology_only.queues)


def test_quorum_comparison_does_not_infer_removal_from_omitted_queues() -> None:
    before = _quorum_capture(_observed_queue("worker", _VHOST, members=["a"], leader="a", online=["a"]))
    explicit = _capture(queues=[], bindings=[])
    omitted = explicit.model_dump(by_alias=True, exclude_unset=True, exclude={"queues"})
    request = QuorumResilienceComparisonRequest()
    omitted_report = before.compare(
        ClusterAuditor(ClusterDefinitionsResponse.model_validate(omitted)), quorum_resilience=request
    ).quorum_resilience
    explicit_report = before.compare(ClusterAuditor(explicit), quorum_resilience=request).quorum_resilience

    assert omitted_report is not None and explicit_report is not None
    assert omitted_report.evidence.after == (ComparisonGap.QUEUES_NOT_CAPTURED,)
    (unknown,) = omitted_report.queues
    (removed,) = explicit_report.queues
    assert unknown.after is removed.after is None
    assert unknown.before == removed.before
    assert unknown.declaration is None
    assert removed.declaration == QuorumQueueDeclarationChange("quorum", None)


def test_quorum_comparison_uses_mapped_identity_and_shared_vhost_scope() -> None:
    def capture(last: str, cluster_id: str | None) -> ClusterAuditor:
        members = ("a", "b", last)
        return _quorum_capture(
            *(_observed_queue("worker", vhost, members=members, online=members, leader="a") for vhost in ("a", "z")),
            cluster_id=cluster_id,
        )

    before, after = capture("c", None), capture("d", _CLUSTER)
    request = QuorumResilienceComparisonRequest(
        scenarios=[_ZONE_LOSS], before_failure_domains=_ZONES, after_failure_domains=_ZONES
    )
    result = compare_captures(
        before, after, before_vhosts=["z", "a"], after_vhosts=["a"], cluster_id=_CLUSTER, quorum_resilience=request
    ).quorum_resilience
    empty = before.compare(
        after, before_vhosts=["z"], after_vhosts=["a"], cluster_id=_CLUSTER, quorum_resilience=request
    ).quorum_resilience

    assert result is not None and empty is not None
    (queue,) = result.queues
    (impact,) = result.scenarios[0].queues
    assert queue.queue == impact.queue == NodeId("a", "worker", NodeKind.QUEUE, _CLUSTER)
    assert impact.before is not None and impact.before.queue == queue.queue
    assert impact.after is not None and impact.after.queue == queue.queue
    gap = (ComparisonGap.OUTSIDE_SHARED_SCOPE,)
    assert result.evidence == empty.evidence == ComparisonEvidence(gap, gap)
    assert not (empty.queues or empty.failure_domains or empty.scenarios[0].queues)
    with pytest.raises(TopologyAnalysisError, match="conflicting cluster IDs"):
        after.compare(capture("d", "other"), cluster_id=_CLUSTER, quorum_resilience=request)


def test_quorum_comparison_request_validates_and_survives_pickle() -> None:
    request = QuorumResilienceComparisonRequest(scenarios=[_ZONE_LOSS], before_failure_domains=_ZONES)
    assert pickle.loads(pickle.dumps(request)) == request
    with pytest.raises(FrozenInstanceError):
        request.scenarios = ()  # type: ignore[misc]
    with pytest.raises(TopologyValidationError, match="nonempty broker names"):
        QuorumResilienceComparisonRequest(after_failure_domains={"": "zone-1"})
    with pytest.raises(TopologyValidationError, match="collection of QuorumFailureScenario"):
        QuorumResilienceComparisonRequest(scenarios=[None])  # type: ignore[list-item]
    auditor = _quorum_capture()
    with pytest.raises(TopologyAnalysisError, match="must be a QuorumResilienceComparisonRequest"):
        auditor.compare(auditor, quorum_resilience=[])  # type: ignore[arg-type]


def _vhost_limits(vhost: str, value: object) -> dict[str, object]:
    return {"vhost": vhost, "component": "vhost-limits", "name": "limits", "value": value}


def test_compare_vhost_queue_limit_with_unchanged_declarations() -> None:
    def capture(cap: int) -> ClusterAuditor:
        return ClusterAuditor(
            _capture(
                vhosts=[_vhost("/pay")],
                queues=[_queue(f"worker-{index}", "/pay") for index in range(18)],
                exchanges=[],
                bindings=[],
                parameters=[_vhost_limits("/pay", {"max-queues": cap})],
            )
        )

    before, after = capture(30), capture(20)
    result = compare_captures(before, after)
    unchanged = before.compare(before)

    assert result != unchanged
    assert result == before.compare(after)
    assert result.vhosts == unchanged.vhosts
    assert result.queues == unchanged.queues
    assert not (result.vhosts.added or result.vhosts.removed or result.vhosts.attributes)
    assert not (result.queues.added or result.queues.removed or result.queues.attributes)
    assert unchanged.vhost_capacity.vhosts == ()
    (row,) = result.vhost_capacity.vhosts
    assert (row.cluster_id, row.vhost) == (_CLUSTER, "/pay")
    assert row.changed_fields == ("max_queues",)
    assert row.indeterminate_fields == ()
    assert row.before is not None and row.after is not None
    assert row.before.max_queues == VhostLimit(VhostLimitStatus.CAPPED, 30)
    assert row.after.max_queues == VhostLimit(VhostLimitStatus.CAPPED, 20)
    assert row.before.captured_queue_count == row.after.captured_queue_count == 18
    assert row.before.queue_limit_minus_captured_count == 12
    assert row.after.queue_limit_minus_captured_count == 2
    (reverse,) = after.compare(before).vhost_capacity.vhosts
    assert (reverse.before, reverse.after) == (row.after, row.before)
    with pytest.raises(FrozenInstanceError):
        row.before.captured_queue_count = 99  # type: ignore[misc]


@pytest.mark.parametrize("after_cap, difference", [(3, 1), (4, 2)])
def test_compare_vhost_queue_counts_even_when_the_difference_is_unchanged(after_cap: int, difference: int) -> None:
    classic = _queue("work", _VHOST)
    stream = _queue("events", _VHOST, **{"x-queue-type": "stream"})
    before = ClusterAuditor(_capture(queues=[classic, classic], parameters=[_vhost_limits(_VHOST, {"max-queues": 3})]))
    after = ClusterAuditor(
        _capture(queues=[stream, classic], parameters=[_vhost_limits(_VHOST, {"max-queues": after_cap})])
    )

    (row,) = before.compare(after).vhost_capacity.vhosts

    assert row.before is not None and row.after is not None
    assert (row.before.captured_queue_count, row.after.captured_queue_count) == (1, 2)
    assert row.before.queue_limit_minus_captured_count == 2
    assert row.after.queue_limit_minus_captured_count == difference
    expected_fields = ("captured_queue_count",) if after_cap == 3 else ("max_queues", "captured_queue_count")
    assert row.changed_fields == expected_fields


def test_compare_connection_cap_only() -> None:
    before, after = (
        ClusterAuditor(_capture(parameters=[_vhost_limits(_VHOST, {"max-queues": 2, "max-connections": connections})]))
        for connections in (30, 0)
    )
    report = before.compare(after).vhost_capacity
    (row,) = report.vhosts
    assert not report.indeterminate
    assert row.changed_fields == ("max_connections",)
    assert row.before is not None and row.after is not None
    assert row.before.max_connections == VhostLimit(VhostLimitStatus.CAPPED, 30)
    assert row.after.max_connections == VhostLimit(VhostLimitStatus.BLOCKED, 0)
    assert row.before.captured_queue_count == row.after.captured_queue_count == 2
    assert row.before.queue_limit_minus_captured_count == row.after.queue_limit_minus_captured_count == 0


def test_compare_blocked_and_unlimited_queue_caps() -> None:
    before, after = (
        ClusterAuditor(_capture(parameters=[_vhost_limits(_VHOST, {"max-queues": cap})])) for cap in (0, -2)
    )
    (row,) = before.compare(after).vhost_capacity.vhosts
    assert row.before is not None and row.after is not None
    assert row.before.max_queues == VhostLimit(VhostLimitStatus.BLOCKED, 0)
    assert row.after.max_queues == VhostLimit(VhostLimitStatus.UNLIMITED, -2)
    assert row.before.queue_limit_minus_captured_count == -2
    assert row.after.queue_limit_minus_captured_count is None
    assert row.indeterminate_fields == ()


@pytest.mark.parametrize("empty_limit", [[], {}])
def test_compare_vhost_capacity_uses_limit_resolution_per_key(empty_limit: object) -> None:
    embedded = {**_vhost(_VHOST), "limits": {"max-queues": 4, "max-connections": 8}}
    clear = "/clear"
    before = ClusterAuditor(_capture(vhosts=[embedded, _vhost(clear)]))
    parameters = [
        _vhost_limits(_VHOST, {"max-queues": 4, "max-connections": 6}),
        _vhost_limits(_VHOST, {"max-queues": 5, "max-connections": 6}),
        _vhost_limits(clear, empty_limit),
    ]
    after = ClusterAuditor(_capture(vhosts=[embedded, _vhost(clear)], parameters=parameters))

    result = before.compare(after).vhost_capacity
    cleared, conflict = result.vhosts

    assert result.indeterminate
    assert cleared.vhost == clear
    unset = VhostLimit(VhostLimitStatus.UNSET)
    cleared_limit = VhostLimit(VhostLimitStatus.CLEARED)
    assert cleared.before == VhostCapacity(unset, unset, 0)
    assert cleared.after == VhostCapacity(cleared_limit, cleared_limit, 0)
    assert cleared.changed_fields == ("max_queues", "max_connections")
    assert cleared.indeterminate_fields == ()
    assert conflict.vhost == _VHOST
    assert conflict.changed_fields == ("max_connections",)
    assert conflict.indeterminate_fields == ("max_queues",)
    assert conflict.before is not None and conflict.after is not None
    assert conflict.before == VhostCapacity(
        VhostLimit(VhostLimitStatus.CAPPED, 4), VhostLimit(VhostLimitStatus.CAPPED, 8), 2
    )
    assert conflict.after == VhostCapacity(VhostLimit(), VhostLimit(VhostLimitStatus.CAPPED, 6), 2)
    assert conflict.before.queue_limit_minus_captured_count == 2
    assert conflict.after.queue_limit_minus_captured_count is None

    reordered = ClusterAuditor(_capture(vhosts=[_vhost(clear), embedded], parameters=parameters[::-1]))
    assert before.compare(reordered).vhost_capacity == result


def test_vhost_capacity_distinguishes_an_omitted_queue_section_from_an_empty_one() -> None:
    def capture(cap: int, *, queues_captured: bool) -> ClusterAuditor:
        payload: dict[str, object] = {
            "vhosts": [_vhost(_VHOST)],
            "global_parameters": [{"name": "internal_cluster_id", "value": _CLUSTER}],
            "parameters": [_vhost_limits(_VHOST, {"max-queues": cap})],
        }
        if queues_captured:
            payload["queues"] = []
        return ClusterAuditor(ClusterDefinitionsResponse.model_validate(payload))

    before, after = capture(4, queues_captured=False), capture(2, queues_captured=True)
    assert (
        before.queue_type_inventory().vhosts[0].queue_count == after.queue_type_inventory().vhosts[0].queue_count == 0
    )

    result = before.compare(after).vhost_capacity
    (row,) = result.vhosts
    assert result.evidence == ComparisonEvidence((ComparisonGap.QUEUES_NOT_CAPTURED,), ())
    assert row.changed_fields == ("max_queues",)
    assert row.indeterminate_fields == ("captured_queue_count",)
    assert row.before is not None and row.after is not None
    assert row.before.captured_queue_count is row.before.queue_limit_minus_captured_count is None
    assert row.after.captured_queue_count == 0
    assert row.after.queue_limit_minus_captured_count == 2

    empty = before.compare(after, before_vhosts=[], after_vhosts=[]).vhost_capacity
    assert empty == VhostCapacityComparison(evidence=result.evidence)


def test_vhost_capacity_uses_declaration_evidence_for_added_and_removed_vhosts() -> None:
    before = ClusterAuditor(_capture(vhosts=[_vhost("/removed")], queues=[], exchanges=[], bindings=[]))
    after = ClusterAuditor(
        _capture(
            vhosts=[_vhost("/added")],
            queues=[],
            exchanges=[],
            bindings=[],
            parameters=[_vhost_limits("/limit-only", {"max-queues": 8})],
            permissions=[_permission("/grant-only", "^$")],
        )
    )

    report = before.compare(after)
    added, grant_only, limit_only, removed = report.vhost_capacity.vhosts

    assert report.vhosts.added == (added.vhost,) == ("/added",)
    assert report.vhosts.removed == (removed.vhost,) == ("/removed",)
    assert added.declaration_change == "added"
    assert removed.declaration_change == "removed"
    assert added.before is removed.after is None
    assert added.after is not None and added.after.captured_queue_count == 0
    assert removed.before is not None and removed.before.captured_queue_count == 0
    assert grant_only.vhost == "/grant-only"
    assert limit_only.vhost == "/limit-only"
    assert grant_only.declaration_change is limit_only.declaration_change is None
    assert grant_only.before is limit_only.before is None
    assert limit_only.after is not None and limit_only.after.queue_limit_minus_captured_count == 8


def test_vhost_capacity_respects_shared_projection_and_explicit_cluster_mapping() -> None:
    def capture(cluster_id: str | None, cap: int) -> ClusterAuditor:
        names = ["/hidden", "/pay"]
        return ClusterAuditor(
            _capture(
                cluster_id,
                vhosts=[_vhost(name) for name in names],
                queues=[],
                exchanges=[],
                bindings=[],
                parameters=[_vhost_limits(name, {"max-queues": cap}) for name in names],
            )
        )

    before, after = capture(None, 5), capture(_CLUSTER, 7)
    scoped = compare_captures(
        before, after, cluster_id=_CLUSTER, before_vhosts=["/pay", "/hidden"], after_vhosts=["/pay"]
    ).vhost_capacity
    empty = before.compare(after, cluster_id=_CLUSTER, before_vhosts=["/pay"], after_vhosts=[]).vhost_capacity
    (row,) = scoped.vhosts
    assert (row.cluster_id, row.vhost) == (_CLUSTER, "/pay")
    assert row.changed_fields == ("max_queues",)
    assert scoped.evidence == ComparisonEvidence(
        (ComparisonGap.OUTSIDE_SHARED_SCOPE,), (ComparisonGap.OUTSIDE_SHARED_SCOPE,)
    )
    assert empty == VhostCapacityComparison(evidence=scoped.evidence)
    with pytest.raises(TopologyAnalysisError, match="conflicting cluster IDs"):
        after.compare(capture("other", 7), cluster_id=_CLUSTER)


def _policy_snapshot(
    cap: int, *, name: str = "budget", dlx: str | None = None, cluster_id: str | None = _CLUSTER
) -> ClusterAuditor:
    arguments = {"x-dead-letter-exchange": dlx} if dlx is not None else {}
    policy = _policy(name, "^worker$", "queues", 10, vhost=_VHOST, definition={"max-length-bytes": cap})
    return ClusterAuditor(
        _capture(
            cluster_id,
            rabbitmq_version="4.3.8",
            queues=[_queue("worker", _VHOST, **arguments)],
            bindings=[_binding("events", "worker", vhost=_VHOST)],
            policies=[policy],
        ),
        queues=[_worker_observation(policy=name, operator_policy=None)],
        exchanges=[],
    )


def test_policy_comparison_reports_byte_cap_regression_with_the_same_selection() -> None:
    before, after = _policy_snapshot(2_048), _policy_snapshot(8_192)
    worker = NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER)
    budget = PolicyId(_VHOST, "budget", PolicyKind.REGULAR, _CLUSTER)
    select, ceiling = PolicyCondition.selects_policy(budget), PolicyCondition.byte_limit_at_most(4_096)
    contracts = (
        PolicyContract("2. Require the same policy and a byte ceiling", worker, (select, ceiling)),
        PolicyContract("1. Require the same policy", worker, (select,)),
    )
    routing = (_contract(),)
    report = compare_captures(before, after, policy_contracts=contracts, routing_contracts=routing)
    changed, steady = report.policy_contracts

    assert tuple(row.contract for row in report.policy_contracts) == contracts
    assert report.policy_selections.changed == ()
    assert report.routing_contracts == before.compare(after, routing_contracts=routing).routing_contracts
    assert (changed.before.verdict, changed.after.verdict) == (RoutingVerdict.SATISFIED, RoutingVerdict.VIOLATED)
    assert not changed.indeterminate
    assert steady.before == steady.after
    for outcome, cap in ((changed.before, 2_048), (changed.after, 8_192)):
        assert outcome.result is not None
        assert outcome.gaps == ()
        selected, size = outcome.result.conditions
        assert selected.evidence == PolicySelection(
            worker, PolicyKind.REGULAR, PolicySelectionStatus.SELECTED, "budget"
        )
        assert isinstance(size.evidence, ConfigurationValue)
        assert size.evidence.value == cap
        assert size.evidence.evidence == (
            ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "max-length-bytes", cap, "budget"),
        )
    assert changed.before.result == before.evaluate_policy_contracts(contracts)[0]
    assert changed.after.result == after.evaluate_policy_contracts(contracts)[0]
    with pytest.raises(FrozenInstanceError):
        changed.after.gaps = (ComparisonGap.OUTSIDE_SHARED_SCOPE,)  # type: ignore[misc]


@pytest.mark.parametrize("contract_cluster", [None, "", _CLUSTER])
def test_policy_comparison_rebases_expected_targets_and_transferred_evidence(contract_cluster: str | None) -> None:
    before = _policy_snapshot(2_048, dlx="parking", cluster_id=None)
    after = _policy_snapshot(2_048, name="replacement", dlx="archive")
    worker = NodeId(_VHOST, "worker", NodeKind.QUEUE, contract_cluster)
    budget = PolicyId(_VHOST, "budget", PolicyKind.REGULAR, contract_cluster)
    parking = NodeId(_VHOST, "parking", NodeKind.EXCHANGE, contract_cluster)
    contract = PolicyContract(
        "Keep the selected policy and parking exchange",
        worker,
        (PolicyCondition.selects_policy(budget), PolicyCondition.dead_letter_exchange_is(parking)),
    )
    with pytest.raises(TopologyAnalysisError, match="cluster_id mapping is required"):
        before.compare(after, policy_contracts=[contract])

    (change,) = before.compare(after, cluster_id=_CLUSTER, policy_contracts=[contract]).policy_contracts
    assert change.contract.queue == NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER)
    assert tuple(condition.expected for condition in change.contract.conditions) == (
        PolicyId(_VHOST, "budget", PolicyKind.REGULAR, _CLUSTER),
        NodeId(_VHOST, "parking", NodeKind.EXCHANGE, _CLUSTER),
    )
    for outcome, verdict, policy_name, exchange in (
        (change.before, RoutingVerdict.SATISFIED, "budget", "parking"),
        (change.after, RoutingVerdict.VIOLATED, "replacement", "archive"),
    ):
        assert outcome.result is not None
        assert outcome.gaps == ()
        assert outcome.result.contract == change.contract
        selection, dlx = outcome.result.conditions
        assert selection.verdict is dlx.verdict is verdict
        assert selection.evidence == PolicySelection(
            change.contract.queue, PolicyKind.REGULAR, PolicySelectionStatus.SELECTED, policy_name
        )
        assert isinstance(dlx.evidence, ConfigurationValue)
        assert dlx.evidence.value == exchange

    left, right = (
        ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology))) for auditor in (before, after)
    )
    assert left.compare(right, cluster_id=_CLUSTER, policy_contracts=[contract]).policy_contracts == (change,)


def test_policy_comparison_marks_only_the_side_outside_its_vhost_projection() -> None:
    before = _policy_snapshot(2_048)
    after = ClusterAuditor(_capture(vhosts=[_vhost("other")], queues=[], exchanges=[], bindings=[]))
    worker = NodeId(_VHOST, "worker", NodeKind.QUEUE)
    contract = PolicyContract("Require a byte ceiling", worker, (PolicyCondition.byte_limit_at_most(4_096),))
    (change,) = before.compare(after, after_vhosts={"other"}, policy_contracts=[contract]).policy_contracts
    assert change.before.verdict is RoutingVerdict.SATISFIED
    assert change.before.gaps == ()
    assert change.after.verdict is RoutingVerdict.UNDETERMINED
    assert change.after.result is None
    assert change.after.gaps == (ComparisonGap.OUTSIDE_SHARED_SCOPE,)
    assert change.indeterminate

    (in_scope,) = before.compare(after, policy_contracts=[contract]).policy_contracts
    assert in_scope.after.result is not None
    assert in_scope.after.gaps == ()
    assert in_scope.after.verdict is RoutingVerdict.UNDETERMINED


def test_policy_comparison_rejects_a_contract_from_another_cluster() -> None:
    source = _policy_snapshot(2_048)
    foreign_queue = NodeId(_VHOST, "worker", NodeKind.QUEUE, "other")
    contract = PolicyContract("Foreign queue", foreign_queue, (PolicyCondition.byte_limit_at_most(4_096),))
    with pytest.raises(TopologyAnalysisError, match="Policy contract queues must belong to the compared cluster"):
        source.compare(source, policy_contracts=[contract])
    with pytest.raises(TopologyAnalysisError, match="sequence of PolicyContract values"):
        source.compare(source, policy_contracts="invalid")  # type: ignore[arg-type]


def test_empty_policy_batch_preserves_existing_positional_comparison_construction() -> None:
    auditor = ClusterAuditor(_capture())
    with patch.object(ClusterAuditor, "evaluate_policy_contracts", side_effect=AssertionError):
        result = auditor.compare(auditor, routing_contracts=[_contract()])
        assert result == auditor.compare(auditor, routing_contracts=[_contract()], policy_contracts=[])
    assert result.policy_contracts == ()
    assert result.permission_exposure == PermissionExposureComparison()
    assert result == CaptureComparison(
        result.cluster_id,
        result.before_vhosts,
        result.after_vhosts,
        result.vhosts,
        result.queues,
        result.exchanges,
        result.shovels,
        result.regular_policies,
        result.operator_policies,
        result.bindings,
        result.policy_selections,
        result.routing_contracts,
        result.effective_queue_settings,
    )


def _permission(vhost: str, write: str, *, principal: str = "writer") -> dict[str, str]:
    return {"vhost": vhost, "user": principal, "configure": "(", "write": write, "read": ""}


def _topic(vhost: str, exchange: str = "events", *, read: str = "") -> dict[str, str]:
    return {"vhost": vhost, "user": "writer", "exchange": exchange, "write": r"^order\.", "read": read}


def _captured_user(name: str, *tags: str) -> dict[str, object]:
    return {"name": name, "tags": list(tags), "password_hash": "test", "hashing_algorithm": "test"}


def test_exposure_wildcard_edit_is_the_same_for_operator_and_application() -> None:
    users = [_captured_user("operator", "administrator"), _captured_user("application")]

    def snapshot(write: str) -> ClusterAuditor:
        return ClusterAuditor(
            _capture(
                users=users,
                permissions=[_permission(_VHOST, write, principal=name) for name in ("operator", "application")],
            )
        )

    before, after = snapshot("^events$"), snapshot(".*")
    forward = before.compare(after).permission_exposure
    reverse = after.compare(before).permission_exposure
    assert tuple(row.principal for row in forward.principals) == ("application", "operator")
    for row, reversed_row in zip(forward.principals, reverse.principals, strict=True):
        assert row.management_tags is None
        assert row.ordinary_vhosts_added == row.ordinary_vhosts_removed == ()
        assert row.before.captured_ordinary_grant_count == row.after.captured_ordinary_grant_count == 1
        assert row.before.captured_ordinary_wildcard_count == 0
        assert row.after.captured_ordinary_wildcard_count == 1
        assert (row.before, row.after) == (reversed_row.after, reversed_row.before)
        (field,) = row.fields
        (reversed_field,) = reversed_row.fields
        assert field.identity == reversed_field.identity == PermissionId(_CLUSTER, _VHOST, row.principal)
        assert field.field == reversed_field.field == "write"
        assert field.kind == reversed_field.kind == "pattern_changed"
        assert (field.before, field.after) == ("^events$", ".*")
        assert (reversed_field.before, reversed_field.after) == (".*", "^events$")
        assert field.entered_wildcard and not field.left_wildcard
        assert reversed_field.left_wildcard and not reversed_field.entered_wildcard
    assert not forward.indeterminate


def test_exposure_comparison_retains_scope_changes_with_equal_counts_and_literal_edits() -> None:
    old_only, new_only = _permission("/old", ".*"), _permission("/new", ".*")
    unchanged_vhost = _permission("/steady", r"^events\.")
    old_topics = [_topic("/old", "", read=".*"), _topic("/left")]
    new_topics = [_topic("/new", "", read=".*"), _topic("/right")]
    old_grants = [old_only, unchanged_vhost, _permission("/left", ".*")]
    new_grants = [new_only, {**unchanged_vhost, "write": ""}, _permission("/right", ".*")]
    users = [_captured_user("writer")]
    before = ClusterAuditor(
        _capture(None, users=users, permissions=[*old_grants, old_only], topic_permissions=old_topics)
    )
    after = ClusterAuditor(_capture(users=users, permissions=new_grants, topic_permissions=new_topics))
    shared = {"/old", "/new", "/steady"}
    before_scope, after_scope = shared | {"/left"}, shared | {"/right"}
    report = compare_captures(
        before, after, cluster_id=_CLUSTER, before_vhosts=before_scope, after_vhosts=after_scope
    ).permission_exposure
    reordered = ClusterAuditor(
        _capture(None, users=users, permissions=old_grants[::-1], topic_permissions=old_topics[::-1])
    )
    assert (
        reordered.compare(
            after, cluster_id=_CLUSTER, before_vhosts=before_scope, after_vhosts=after_scope
        ).permission_exposure
        == report
    )
    (row,) = report.principals
    assert row.before == row.after
    assert row.before.captured_ordinary_grant_count == 2
    assert row.before.captured_ordinary_wildcard_count == 1
    assert row.before.captured_topic_grant_count == row.before.captured_topic_wildcard_count == 1
    assert row.management_tags is None
    assert (row.ordinary_vhosts_added, row.ordinary_vhosts_removed) == (("/new",), ("/old",))
    assert row.topic_exchanges_added == (("/new", ""),)
    assert row.topic_exchanges_removed == (("/old", ""),)
    assert tuple(field for field in row.fields if field.kind == "pattern_changed") == (
        PermissionFieldChange(PermissionId(_CLUSTER, "/steady", "writer"), "write", r"^events\.", ""),
    )
    assert [
        (field.identity.vhost, field.identity.exchange, field.field, field.kind)
        for field in row.fields
        if field.entered_wildcard
    ] == [
        ("/new", None, "write", "grant_added"),
        ("/new", "", "read", "grant_added"),
    ]
    assert [
        (field.identity.vhost, field.identity.exchange, field.field, field.kind)
        for field in row.fields
        if field.left_wildcard
    ] == [
        ("/old", None, "write", "grant_removed"),
        ("/old", "", "read", "grant_removed"),
    ]
    gaps = (ComparisonGap.OUTSIDE_SHARED_SCOPE,)
    assert report.permissions_evidence == report.topic_permissions_evidence == ComparisonEvidence(gaps, gaps)
    assert report.users_evidence == ComparisonEvidence()
    assert report.indeterminate
    with pytest.raises(FrozenInstanceError):
        row.fields = ()  # type: ignore[misc]


def test_exposure_comparison_reports_tag_membership_once_outside_shared_grant_scope() -> None:
    before = ClusterAuditor(
        _capture(
            users=[_captured_user("operator"), _captured_user("steady", "monitoring", "monitoring")],
            permissions=[_permission("/before-only", ".*", principal="operator")],
        )
    )
    after = ClusterAuditor(
        _capture(users=[_captured_user("steady", "monitoring"), _captured_user("operator", "administrator")])
    )
    before_scope, after_scope = {"/before-only"}, {"/after-only"}
    (row,) = before.compare(after, before_vhosts=before_scope, after_vhosts=after_scope).permission_exposure.principals
    (reverse,) = after.compare(
        before, before_vhosts=after_scope, after_vhosts=before_scope
    ).permission_exposure.principals
    assert row.principal == "operator"
    assert not row.fields and not row.ordinary_vhosts_removed
    assert row.before.captured_ordinary_grant_count == row.after.captured_ordinary_grant_count == 0
    assert row.management_tags == ManagementTagChange((), ("administrator",))
    assert row.management_tags.added == ("administrator",)
    assert row.management_tags.removed == ()
    assert reverse.management_tags == ManagementTagChange(("administrator",), ())
    assert reverse.management_tags.removed == ("administrator",)


@pytest.mark.parametrize(
    ("later_users", "tag_gap", "section_gaps"),
    [
        ({}, ComparisonGap.USERS_NOT_CAPTURED, (ComparisonGap.USERS_NOT_CAPTURED,)),
        ({"users": []}, ComparisonGap.USER_NOT_DECLARED, ()),
        (
            {"users": [_captured_user("operator"), _captured_user("operator", "administrator")]},
            ComparisonGap.AMBIGUOUS_DECLARATION,
            (),
        ),
    ],
)
def test_exposure_comparison_preserves_gaps_for_unavailable_tag_membership(
    later_users: dict[str, object], tag_gap: ComparisonGap, section_gaps: tuple[ComparisonGap, ...]
) -> None:
    before = ClusterAuditor(
        _capture(
            users=[_captured_user("operator", "administrator")],
            permissions=[_permission("/left", ".*", principal="operator")],
        )
    )
    later = ClusterAuditor(
        ClusterDefinitionsResponse.model_validate(
            {"vhosts": [], "permissions": [], "topic_permissions": [], **later_users}
        )
    )
    report = before.compare(
        later, cluster_id=_CLUSTER, before_vhosts={"/left"}, after_vhosts={"/right"}
    ).permission_exposure
    (row,) = report.principals
    assert not row.fields and not row.ordinary_vhosts_removed
    assert row.management_tags == ManagementTagChange(("administrator",), None, ComparisonEvidence(after=(tag_gap,)))
    assert row.management_tags.added is row.management_tags.removed is None
    assert report.users_evidence == ComparisonEvidence(after=section_gaps)
    assert report.indeterminate


@pytest.mark.parametrize("topics_captured", [False, True])
def test_exposure_comparison_distinguishes_topic_removal_from_omission(topics_captured: bool) -> None:
    before = ClusterAuditor(
        _capture(
            users=[_captured_user("writer")],
            permissions=[_permission(_VHOST, "^events$")],
            topic_permissions=[{**_topic(_VHOST, ""), "write": ".*"}],
        )
    )
    sections: dict[str, list[object]] = {"topic_permissions": []} if topics_captured else {}
    after = ClusterAuditor(
        ClusterDefinitionsResponse.model_validate(
            {"users": [_captured_user("writer")], "permissions": [_permission(_VHOST, ".*")], **sections}
        )
    )
    report = before.compare(after, cluster_id=_CLUSTER).permission_exposure
    (row,) = report.principals
    assert row.before.captured_topic_grant_count == row.before.captured_topic_wildcard_count == 1
    assert (
        row.after.captured_topic_grant_count
        == row.after.captured_topic_wildcard_count
        == (0 if topics_captured else None)
    )
    topic_fields = tuple(field for field in row.fields if field.identity.exchange is not None)
    if topics_captured:
        identity = PermissionId(_CLUSTER, _VHOST, "writer", "")
        assert row.topic_exchanges_removed == ((_VHOST, ""),)
        assert topic_fields == (
            PermissionFieldChange(identity, "write", ".*", None),
            PermissionFieldChange(identity, "read", "", None),
        )
        assert topic_fields[0].left_wildcard
        assert not report.indeterminate
    else:
        assert not row.topic_exchanges_removed and not topic_fields
        assert report.topic_permissions_evidence == ComparisonEvidence(
            after=(ComparisonGap.TOPIC_PERMISSIONS_NOT_CAPTURED,)
        )


def test_exposure_comparison_retains_section_gaps_with_no_principals() -> None:
    before = ClusterAuditor(_capture())
    after = ClusterAuditor(ClusterDefinitionsResponse.model_validate({"vhosts": []}))
    result = before.compare(after, cluster_id=_CLUSTER).permission_exposure
    assert result.principals == ()
    assert result.permissions_evidence == ComparisonEvidence(after=(ComparisonGap.PERMISSIONS_NOT_CAPTURED,))
    assert result.topic_permissions_evidence == ComparisonEvidence(
        after=(ComparisonGap.TOPIC_PERMISSIONS_NOT_CAPTURED,)
    )
    assert result.users_evidence == ComparisonEvidence(after=(ComparisonGap.USERS_NOT_CAPTURED,))
    assert result.indeterminate


def test_compare_permission_patterns_by_vhost_principal_and_exchange() -> None:
    east = _permission("/east", r"^orders\.in$")
    west = _permission("/west", r"^\w+$")
    events_east, events_west, archive = _topic("/east"), _topic("/west"), _topic("/west", "archive")
    added = _permission("/east", "", principal="reader")
    before = ClusterAuditor(
        _capture(permissions=[west, east, east], topic_permissions=[events_west, archive, events_east])
    )
    reordered = ClusterAuditor(
        _capture(permissions=[east, west], topic_permissions=[events_east, events_west, archive])
    )
    same = before.compare(reordered)
    assert same == before.compare(before)
    assert same.permissions == PermissionComparison()
    empty_topics: PermissionComparison[VhostTopicPermission] = PermissionComparison()
    assert same.topic_permissions == empty_topics

    later = ClusterAuditor(
        _capture(
            permissions=[{**east, "write": r"^orders[.]in$"}, west, added],
            topic_permissions=[events_east, {**archive, "read": r"^\d+\t$"}],
        )
    )
    result = compare_captures(before, later)
    assert result == reordered.compare(later)
    assert result.permissions == PermissionComparison(
        added=(
            PermissionChange(PermissionId(_CLUSTER, "/east", "reader"), (), (VhostPermission("reader", "(", "", ""),)),
        ),
        changed=(
            PermissionChange(
                PermissionId(_CLUSTER, "/east", "writer"),
                (VhostPermission("writer", "(", r"^orders\.in$", ""),),
                (VhostPermission("writer", "(", r"^orders[.]in$", ""),),
            ),
        ),
    )
    assert result.topic_permissions == PermissionComparison(
        removed=(
            PermissionChange(
                PermissionId(_CLUSTER, "/west", "writer", "events"),
                (VhostTopicPermission("writer", "events", r"^order\.", ""),),
                (),
            ),
        ),
        changed=(
            PermissionChange(
                PermissionId(_CLUSTER, "/west", "writer", "archive"),
                (VhostTopicPermission("writer", "archive", r"^order\.", ""),),
                (VhostTopicPermission("writer", "archive", r"^order\.", r"^\d+\t$"),),
            ),
        ),
    )
    with pytest.raises(FrozenInstanceError):
        result.permissions.changed[0].after = ()  # type: ignore[misc]


@pytest.mark.parametrize("permissions_captured", [False, True])
@pytest.mark.parametrize("topics_captured", [False, True])
def test_compare_grant_section_omission_and_emptiness_independently(
    permissions_captured: bool, topics_captured: bool
) -> None:
    before = ClusterAuditor(_capture(permissions=[_permission(_VHOST, ".*")], topic_permissions=[_topic(_VHOST)]))
    sections: dict[str, object] = {}
    if permissions_captured:
        sections["permissions"] = []
    if topics_captured:
        sections["topic_permissions"] = []
    after = ClusterAuditor(ClusterDefinitionsResponse.model_validate({"vhosts": [], **sections}))
    forward = before.compare(after, cluster_id=_CLUSTER)
    reverse = after.compare(before, cluster_id=_CLUSTER)

    for delta, reversed_delta, captured, gap in (
        (forward.permissions, reverse.permissions, permissions_captured, ComparisonGap.PERMISSIONS_NOT_CAPTURED),
        (
            forward.topic_permissions,
            reverse.topic_permissions,
            topics_captured,
            ComparisonGap.TOPIC_PERMISSIONS_NOT_CAPTURED,
        ),
    ):
        assert not delta.added and not delta.changed and not delta.ambiguous
        assert not reversed_delta.removed and not reversed_delta.changed and not reversed_delta.ambiguous
        assert delta.indeterminate == reversed_delta.indeterminate == (not captured)
        assert delta.evidence == ComparisonEvidence(after=() if captured else (gap,))
        assert reversed_delta.evidence == ComparisonEvidence(before=() if captured else (gap,))
        if captured:
            (removed,) = delta.removed
            (added,) = reversed_delta.added
            assert removed.before == added.after
            assert removed.after == added.before == ()
        else:
            assert delta.removed == reversed_delta.added == ()


def test_conflicting_permission_rows_keep_each_candidate_and_do_not_mask_other_changes() -> None:
    first = _permission(_VHOST, "z")
    second = {**first, "configure": "", "read": r"\."}
    stable = _permission(_VHOST, ".*", principal="another")
    topic = _topic(_VHOST)
    alternate_topic = {**topic, "write": "(", "read": "z"}
    before = ClusterAuditor(
        _capture(permissions=[first, second, first, stable], topic_permissions=[topic, alternate_topic])
    )
    after = ClusterAuditor(_capture(permissions=[{**stable, "configure": "^$"}, first], topic_permissions=[]))
    result = before.compare(after)
    assert result.permissions == PermissionComparison(
        changed=(
            PermissionChange(
                PermissionId(_CLUSTER, _VHOST, "another"),
                (VhostPermission("another", "(", ".*", ""),),
                (VhostPermission("another", "^$", ".*", ""),),
            ),
        ),
        ambiguous=(
            PermissionChange(
                PermissionId(_CLUSTER, _VHOST, "writer"),
                (VhostPermission("writer", "", "z", r"\."), VhostPermission("writer", "(", "z", "")),
                (VhostPermission("writer", "(", "z", ""),),
            ),
        ),
        evidence=ComparisonEvidence(before=(ComparisonGap.AMBIGUOUS_DECLARATION,)),
    )
    (conflict,) = result.topic_permissions.ambiguous
    assert conflict.identity == PermissionId(_CLUSTER, _VHOST, "writer", "events")
    assert conflict.before == (
        VhostTopicPermission("writer", "events", "(", "z"),
        VhostTopicPermission("writer", "events", r"^order\.", ""),
    )
    assert conflict.after == ()
    assert result.topic_permissions.removed == (conflict,)
    assert result.topic_permissions.indeterminate
    assert result.topic_permissions.evidence == ComparisonEvidence(before=(ComparisonGap.AMBIGUOUS_DECLARATION,))
    exposure = after.compare(before).permission_exposure
    stable_change, writer = exposure.principals
    assert stable_change.fields == (
        PermissionFieldChange(PermissionId(_CLUSTER, _VHOST, "another"), "configure", "^$", "("),
    )
    assert writer.topic_exchanges_added == ((_VHOST, "events"),)
    assert writer.fields == ()
    assert writer.ambiguous_topic_permissions == (PermissionChange(conflict.identity, conflict.after, conflict.before),)
    assert writer.ambiguous_permissions[0].after == result.permissions.ambiguous[0].before
    assert writer.after.captured_topic_grant_count == 1
    assert writer.after.captured_topic_wildcard_count == 0
    assert writer.management_tags == ManagementTagChange(
        None, None, ComparisonEvidence((ComparisonGap.USER_NOT_DECLARED,), (ComparisonGap.USER_NOT_DECLARED,))
    )

    missing = ClusterAuditor.from_topology(
        ClusterTopology(frozenset(), frozenset(), frozenset(), frozenset(), cluster_id=_CLUSTER)
    )
    with_gaps = missing.compare(before).topic_permissions
    assert with_gaps.evidence == ComparisonEvidence(
        before=(ComparisonGap.TOPIC_PERMISSIONS_NOT_CAPTURED,), after=(ComparisonGap.AMBIGUOUS_DECLARATION,)
    )
    (unpaired,) = with_gaps.ambiguous
    assert unpaired.before is None and unpaired.after == conflict.before
    assert with_gaps.added == with_gaps.removed == with_gaps.changed == ()
    (writer_with_gap,) = missing.compare(before).permission_exposure.principals
    assert writer_with_gap.ambiguous_topic_permissions == (unpaired,)
    assert writer_with_gap.before.captured_topic_grant_count is None


def test_permission_comparison_uses_shared_vhosts_and_correlates_cluster_identity() -> None:
    left, shared, right = "/left", "/shared", "/right"
    before = ClusterAuditor(
        _capture(
            None,
            permissions=[_permission(left, ".*"), _permission(shared, "")],
            topic_permissions=[_topic(left), _topic(shared)],
        )
    )
    after = ClusterAuditor(
        _capture(permissions=[_permission(shared, ".*"), _permission(right, ".*")], topic_permissions=[_topic(right)])
    )
    result = before.compare(after, cluster_id=_CLUSTER, before_vhosts=[left, shared], after_vhosts=[shared, right])
    (ordinary,) = result.permissions.changed
    (topic,) = result.topic_permissions.removed
    assert ordinary.identity == PermissionId(_CLUSTER, shared, "writer")
    assert topic.identity == PermissionId(_CLUSTER, shared, "writer", "events")
    assert result.permissions.added == result.permissions.removed == ()
    assert result.topic_permissions.added == ()
    for evidence in (result.permissions.evidence, result.topic_permissions.evidence):
        assert evidence == ComparisonEvidence(
            (ComparisonGap.OUTSIDE_SHARED_SCOPE,), (ComparisonGap.OUTSIDE_SHARED_SCOPE,)
        )


def test_identical_and_reordered_exports_have_equal_results() -> None:
    definitions = _capture(
        bindings=[
            _binding("events", "worker", vhost=_VHOST, arguments={"b": 1, "a": {"two": 2, "one": None}}),
            _binding("events", "worker", vhost=_VHOST, arguments={"a": {"one": None, "two": 9}, "b": 1}),
            _binding("events", "worker", "other", vhost=_VHOST),
        ],
    )
    reordered = definitions.model_dump(by_alias=True, exclude_unset=True)
    for key in ("queues", "exchanges", "bindings"):
        reordered[key].reverse()
    reordered["bindings"][-1]["arguments"] = {"a": {"one": None, "two": 2}, "b": 1}

    auditor = ClusterAuditor(definitions, queues=[], exchanges=[])
    other = ClusterAuditor(ClusterDefinitionsResponse.model_validate(reordered), queues=[], exchanges=[])
    contracts = [_contract()]
    same = auditor.compare(auditor, routing_contracts=contracts)

    assert compare_captures(auditor, other, routing_contracts=contracts) == same
    assert same.bindings == BindingComparison()
    assert not (same.queues.added or same.queues.removed or same.queues.attributes)
    assert same.routing_contracts[0].before == same.routing_contracts[0].after
    assert same.routing_contracts[0].before.verdict is RoutingVerdict.SATISFIED
    with pytest.raises(FrozenInstanceError):
        same.cluster_id = "another"  # type: ignore[misc]


def test_removed_parallel_binding_changes_contract_and_preserves_binding_identity() -> None:
    removed = _binding("events", "worker", vhost=_VHOST, arguments={"nested": {"enabled": None}})
    retained = _binding("events", "worker", "other", vhost=_VHOST, arguments={"nested": {"enabled": None}})
    # This parallel binding shares both endpoints and the empty key, but has
    # different arguments. Remove it too so the contract stops being satisfied.
    parallel = _binding("events", "worker", vhost=_VHOST, arguments={"nested": {"enabled": False}})
    before = ClusterAuditor(_capture(bindings=[parallel, retained, removed]))
    after = ClusterAuditor(_capture(bindings=[retained]))
    result = compare_captures(before, after, routing_contracts=[_contract(_CLUSTER)])

    assert result.bindings.added == ()
    assert result.bindings.removed == tuple(sorted(result.bindings.removed, key=edge_sort_key))
    assert [(edge.routing_key, edge.arguments) for edge in result.bindings.removed] == [
        ("", '{"nested": {"enabled": false}}'),
        ("", '{"nested": {"enabled": null}}'),
    ]
    (routing,) = result.routing_contracts
    assert routing.before.verdict is RoutingVerdict.SATISFIED
    assert routing.after.verdict is RoutingVerdict.VIOLATED
    assert routing.before.result is not None
    assert routing.after.result is not None
    assert routing.before.result.established_destinations == (NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER),)
    assert routing.after.result.established_destinations == ()


def test_declaration_attributes_and_observed_policy_selections() -> None:
    regular = _policy("retention", r"^worker$", "queues", 10, vhost=_VHOST, definition={"message-ttl": 100})
    operator = {
        "component": "operator_policy",
        "vhost": _VHOST,
        "name": "operator",
        "value": {"pattern": r"^worker$", "apply-to": "queues", "definition": {"message-ttl": 200}, "priority": 0},
    }
    before = ClusterAuditor(
        _capture(policies=[regular], parameters=[operator]),
        queues=[_worker_observation(policy="retention", operator_policy=None)],
        exchanges=[],
    )
    after = ClusterAuditor(
        _capture(
            queues=[dict(_queue("worker", _VHOST, other=3), durable=False), _queue("new", _VHOST)],
            policies=[dict(regular, priority=11)],
            parameters=[operator],
        ),
        queues=[_worker_observation(policy=None, operator_policy="operator", durable=False)],
        exchanges=[],
    )
    result = before.compare(after)
    worker = NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER)

    assert result.queues.added == (NodeId(_VHOST, "new", NodeKind.QUEUE, _CLUSTER),)
    assert result.queues.removed == (NodeId(_VHOST, "archive", NodeKind.QUEUE, _CLUSTER),)
    (attributes,) = result.queues.attributes
    assert attributes.identity == worker
    assert attributes.changed_fields == ("arguments", "durable")
    assert attributes.indeterminate_fields == ()
    assert result.regular_policies.attributes[0].changed_fields == ("priority",)
    assert [
        (row.before.resource, row.before.kind, row.before.policy_name, row.after.policy_name)
        for row in result.policy_selections.changed
    ] == [(worker, PolicyKind.REGULAR, "retention", None), (worker, PolicyKind.OPERATOR, None, "operator")]


def test_effective_queue_settings_compare_resolved_values_when_policy_name_is_unchanged() -> None:
    def snapshot(cluster_id: str | None, ttl: int, length: int, byte_limit: int, exchange: str) -> ClusterAuditor:
        policy = _policy(
            "retention",
            ".*",
            "queues",
            10,
            vhost=_VHOST,
            definition={
                "message-ttl": ttl,
                "max-length": length,
                "max-length-bytes": byte_limit,
                "dead-letter-exchange": exchange,
            },
        )
        return ClusterAuditor(
            _capture(
                cluster_id,
                rabbitmq_version="4.3.8",
                queues=[
                    _queue("worker", _VHOST),
                    _queue(
                        "archive",
                        _VHOST,
                        **{"x-message-ttl": 30_000, "x-max-length-bytes": 100, "x-dead-letter-exchange": "parking"},
                    ),
                    _queue("outside", "other"),
                ],
                vhosts=[_vhost(_VHOST), _vhost("other")],
                policies=[policy],
                parameters=[
                    {
                        "component": "operator_policy",
                        "vhost": _VHOST,
                        "name": "cap",
                        "value": {
                            "pattern": ".*",
                            "apply-to": "queues",
                            "priority": 0,
                            "definition": {"max-length": 5},
                        },
                    }
                ],
            ),
            queues=[
                _observed_queue(
                    name,
                    _VHOST,
                    type="classic",
                    arguments={"x-queue-type": "classic"},
                    policy="retention",
                    operator_policy="cap",
                )
                for name in ("worker", "archive")
            ],
            exchanges=[],
        )

    before = snapshot(None, 3_600_000, 100, 1_000, "parking")
    after = snapshot(_CLUSTER, 60_000, 200, 2_000, "")
    report = before.compare(after, cluster_id=_CLUSTER, before_vhosts=[_VHOST], after_vhosts=[_VHOST])
    effective = report.effective_queue_settings
    assert report.policy_selections.changed == ()
    assert report.regular_policies.attributes[0].changed_fields == ("definition",)
    assert not effective.indeterminate
    assert all(row.queue == NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER) for row in effective.changed)
    assert [(row.setting, row.before.value, row.after.value) for row in effective.changed] == [
        ("dead_letter_exchange", "parking", ""),
        ("max_length_bytes", 1_000, 2_000),
        ("message_ttl_ms", 3_600_000, 60_000),
    ]
    assert effective.changed[0].after.status is ConfigurationStatus.KNOWN
    ttl_change = effective.changed[-1]
    assert {(item.source, item.policy_name, item.value) for item in ttl_change.before.evidence} == {
        (ConfigurationSource.REGULAR_POLICY, "retention", 3_600_000),
    }

    transferred = (
        ClusterAuditor.from_topology(before.topology)
        .compare(after, cluster_id=_CLUSTER, before_vhosts=[_VHOST], after_vhosts=[_VHOST])
        .effective_queue_settings
    )
    assert transferred.changed == effective.changed
    assert transferred.unavailable == ()
    assert transferred.evidence == ComparisonEvidence(before=(ComparisonGap.DEFINITIONS_NOT_CAPTURED,))


def _stream_capture(
    declared: dict[str, object] | None,
    observed: dict[str, object] | None,
    *,
    version: str = "4.4.2",
) -> ClusterAuditor:
    queue = _queue("history", _VHOST, **(declared or {}))
    if declared is None:
        del queue["arguments"]
    definitions = _capture(rabbitmq_version=version, vhosts=[_vhost(_VHOST, "stream")], queues=[queue], bindings=[])
    if observed is None:
        return ClusterAuditor(definitions)
    observation = _observed_queue(
        "history",
        _VHOST,
        type="stream",
        arguments={"x-queue-type": "stream", **observed},
        policy=None,
        operator_policy=None,
    )
    return ClusterAuditor(definitions, queues=[observation], exchanges=[])


def test_stream_comparison_detects_observed_segment_conflict_under_unchanged_declaration() -> None:
    key = "x-stream-max-segment-size-bytes"
    before = _stream_capture({key: 100}, {key: 100})
    after = _stream_capture({key: 100}, {key: 200})
    comparison = before.compare(after)
    assert comparison.queues.attributes == ()
    assert comparison.effective_queue_settings.changed == comparison.effective_queue_settings.unavailable == ()
    evidence = comparison.stream_configuration_evidence
    (change,) = evidence.changed
    assert change.queue == NodeId(_VHOST, "history", NodeKind.QUEUE, _CLUSTER)
    assert change.setting == "stream_max_segment_size_bytes"
    assert isinstance(change.after, StreamSegmentSize)
    assert change.before.value is change.after.value is None
    assert change.before.status is change.after.status is ConfigurationStatus.UNKNOWN
    assert change.before.declared_argument.value == change.after.declared_argument.value == 100
    assert (change.before.observed_argument.value, change.after.observed_argument.value) == (100, 200)
    assert not change.before.arguments_conflict and change.after.arguments_conflict
    assert evidence.conflicts == (change,)
    assert evidence.indeterminate and not evidence.unavailable
    persistent = after.compare(after).stream_configuration_evidence
    assert not persistent.changed and persistent.conflicts[0].after == change.after
    resolved = after.compare(before).stream_configuration_evidence
    assert resolved.changed == resolved.conflicts
    assert resolved.changed[0].before == change.after
    assert resolved.changed[0].after == change.before


@pytest.mark.parametrize("version", ["4.2.9", "4.3.9", "4.4.2"])
def test_stream_offset_evidence_tracks_exact_echoes_independently_of_applicability(version: str) -> None:
    key = "x-stream-initial-offset"
    before = _stream_capture({key: 0}, {key: 0}, version=version)
    after = _stream_capture({key: 0}, {key: 2**62 - 1}, version=version)
    report = compare_captures(before, after).stream_configuration_evidence
    (row,) = report.changed
    assert report.conflicts == (row,)
    assert row.setting == "stream_initial_offset"
    assert isinstance(row.before, StreamInitialOffset)
    assert row.after.declared_argument.value == row.before.observed_argument.value == 0
    assert row.after.observed_argument.value == 2**62 - 1
    assert row.after.arguments_conflict
    assert row.after.status is (
        ConfigurationStatus.UNKNOWN if version == "4.4.2" else ConfigurationStatus.NOT_APPLICABLE
    )
    assert report == pickle.loads(pickle.dumps(report))
    with pytest.raises(FrozenInstanceError):
        row.queue = NodeId(_VHOST, "other", NodeKind.QUEUE, _CLUSTER)  # type: ignore[misc]


def test_stream_evidence_distinguishes_unavailable_omitted_and_null_inputs() -> None:
    key = "x-stream-initial-offset"
    missing = _stream_capture(None, None)
    unset = _stream_capture({}, {})
    null = _stream_capture({}, {key: None})
    gained = missing.compare(unset).stream_configuration_evidence
    assert gained.changed == gained.unavailable
    assert [row.setting for row in gained.changed] == ["stream_initial_offset", "stream_max_segment_size_bytes"]
    for row in gained.changed:
        assert row.before.declared_argument.uncertainties == (ConfigurationUncertainty.ARGUMENTS_NOT_CAPTURED,)
        assert row.before.observed_argument.uncertainties == (ConfigurationUncertainty.OBSERVATIONS_NOT_CAPTURED,)
        assert row.after.declared_argument.status is row.after.observed_argument.status is ConfigurationStatus.UNSET
    assert unset.compare(unset).stream_configuration_evidence == StreamConfigurationEvidenceComparison()
    unknown = unset.compare(null).stream_configuration_evidence
    (change,) = unknown.changed
    assert unknown.unavailable == (change,) and not unknown.conflicts
    assert change.after.observed_argument.uncertainties == (ConfigurationUncertainty.CAPTURED_NULL,)
    assert change.after.observed_argument.evidence == (
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, key, None),
    )


@pytest.mark.parametrize("key", ["x-stream-initial-offset", "x-stream-max-segment-size-bytes"])
def test_stream_evidence_distinguishes_a_conflicting_null_from_an_omitted_key(key: str) -> None:
    before = _stream_capture({key: 42}, {})
    after = _stream_capture({key: 42}, {key: None})
    evidence = before.compare(after).stream_configuration_evidence
    (change,) = evidence.changed
    assert evidence.unavailable == evidence.conflicts == (change,)
    assert not change.before.arguments_conflict
    assert change.after.arguments_conflict
    assert change.after.observed_argument.uncertainties == (ConfigurationUncertainty.CAPTURED_NULL,)


def test_stream_evidence_uses_mapped_id_shared_scope_and_resolved_types() -> None:
    def capture(cluster: str | None, offset: int, other_type: str) -> ClusterAuditor:
        return ClusterAuditor(
            _capture(
                cluster,
                rabbitmq_version="4.4.2",
                bindings=[],
                vhosts=[_vhost(vhost, "stream") for vhost in ("b", "a", "outside")],
                queues=[
                    *[_queue("log", vhost, **{"x-stream-initial-offset": offset}) for vhost in ("b", "a", "outside")],
                    _queue("changed-type", "a", **{"x-queue-type": other_type}),
                    _queue(f"only-{offset}", "a"),
                ],
            )
        )

    before, after = capture(None, 0, "classic"), capture(_CLUSTER, 42, "stream")
    for left, right in ((before, after), (after, before)):
        evidence = compare_captures(
            left, right, cluster_id=_CLUSTER, before_vhosts=["b", "a", "outside"], after_vhosts=["a", "b"]
        ).stream_configuration_evidence
        assert [row.queue for row in evidence.changed] == [
            NodeId(vhost, "log", NodeKind.QUEUE, _CLUSTER) for vhost in ("a", "b")
        ]
        assert [(row.queue.vhost, row.queue.name, row.setting) for row in evidence.unavailable] == [
            (vhost, "log", setting)
            for vhost in ("a", "b")
            for setting in ("stream_initial_offset", "stream_max_segment_size_bytes")
        ]
        assert evidence.evidence.before == evidence.evidence.after == (ComparisonGap.OUTSIDE_SHARED_SCOPE,)


def test_stream_evidence_keeps_missing_topology_metadata_unknown() -> None:
    queue = QueueNode(NodeId(_VHOST, "history", NodeKind.QUEUE, _CLUSTER), "stream", True)
    topology = ClusterTopology(frozenset(), frozenset({queue}), frozenset(), frozenset(), cluster_id=_CLUSTER)
    auditor = ClusterAuditor.from_topology(topology)
    evidence = auditor.compare(auditor).stream_configuration_evidence
    assert evidence.indeterminate and not evidence.changed and not evidence.conflicts
    assert len(evidence.unavailable) == 2
    assert all(
        row.before.uncertainties == (ConfigurationUncertainty.CONFIGURATION_NOT_CAPTURED,)
        for row in evidence.unavailable
    )


@pytest.mark.parametrize("key", ["x-stream-initial-offset", "x-stream-max-segment-size-bytes"])
def test_stream_evidence_keeps_malformed_text_unavailable(key: str) -> None:
    before = _stream_capture({key: "[redacted 1]"}, {})
    after = _stream_capture({key: "[redacted 2]"}, {})
    evidence = before.compare(after).stream_configuration_evidence
    assert not evidence.changed and not evidence.conflicts
    (row,) = evidence.unavailable
    assert row.after.declared_argument.uncertainties == (ConfigurationUncertainty.INVALID_VALUE,)
    assert "redacted" not in repr(evidence)


def test_stream_evidence_compares_policy_values_and_provenance_without_claiming_applied_sizes() -> None:
    key = "stream-max-segment-size-bytes"

    def capture(policy: str, size: int, effective: int) -> ClusterAuditor:
        arguments = {"x-queue-type": "stream", f"x-{key}": 100}
        return ClusterAuditor(
            _capture(
                rabbitmq_version="4.4.2",
                queues=[_queue("history", _VHOST, **arguments)],
                bindings=[],
                policies=[_policy(policy, ".*", "streams", 1, vhost=_VHOST, definition={key: size})],
            ),
            queues=[
                _observed_queue(
                    "history",
                    _VHOST,
                    type="stream",
                    arguments=arguments,
                    policy=policy,
                    operator_policy=None,
                    effective_policy_definition={key: effective},
                )
            ],
            exchanges=[],
        )

    before = capture("sizing", 50, 50)
    after = capture("sizing", 25, 25)
    evidence = before.compare(after).stream_configuration_evidence
    assert not evidence.indeterminate
    (row,) = evidence.changed
    assert row.setting == "stream_max_segment_size_bytes"
    assert row.before.value is row.after.value is None
    assert ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, key, 50, "sizing") in row.before.evidence
    assert ConfigurationEvidence(ConfigurationSource.EFFECTIVE_POLICY, key, 25) in row.after.evidence
    renamed = after.compare(capture("new", 25, 25)).stream_configuration_evidence
    assert renamed.changed[0].before == row.after
    conflict = after.compare(capture("sizing", 25, 10)).stream_configuration_evidence
    assert conflict.changed == conflict.conflicts
    assert not conflict.conflicts[0].after.arguments_conflict
    assert ConfigurationUncertainty.CONFLICTING_EVIDENCE in conflict.conflicts[0].after.uncertainties


def test_effective_quorum_delivery_limit_changes_under_the_same_policy() -> None:
    def capture(limit: int) -> ClusterAuditor:
        policy = _policy("work", ".*", "quorum_queues", 1, vhost=_VHOST, definition={"delivery-limit": limit})
        return ClusterAuditor(
            _capture(
                rabbitmq_version="4.4.2",
                vhosts=[_vhost(_VHOST, "quorum")],
                queues=[_queue("worker", _VHOST), _queue("archive", _VHOST, **{"x-delivery-limit": 1})],
                policies=[policy],
            ),
            queues=[
                _observed_queue(name, _VHOST, policy="work", operator_policy=None) for name in ("worker", "archive")
            ],
            exchanges=[],
        )

    before, after = capture(20), capture(5)
    report = before.compare(after)
    assert report.regular_policies.attributes[0].changed_fields == ("definition",)
    assert report.policy_selections.changed == ()
    settings = report.effective_queue_settings
    (change,) = settings.changed
    assert change.queue == NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER)
    assert (change.setting, change.before.value, change.after.value) == ("delivery_limit", 20, 5)
    assert change.after.evidence == (
        ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "delivery-limit", 5, "work"),
    )
    assert settings.indeterminate
    assert [(row.queue.name, row.setting) for row in settings.unavailable] == [
        (queue, setting)
        for queue in ("archive", "worker")
        for setting in ("consumer_disconnected_timeout", "consumer_timeout")
    ]
    assert all(
        row.before.uncertainties == row.after.uncertainties == (ConfigurationUncertainty.BROKER_DEFAULT_NOT_CAPTURED,)
        for row in settings.unavailable
    )


def _delivery_capture(version: str, **arguments: object) -> ClusterAuditor:
    return ClusterAuditor(
        _capture(
            rabbitmq_version=version,
            queues=[_queue("worker", _VHOST, **{"x-queue-type": "quorum", **arguments})],
            bindings=[],
        )
    )


def test_effective_quorum_settings_compare_version_rules_and_derived_retry_bound() -> None:
    before = _delivery_capture("4.2.9")
    after = _delivery_capture(
        "4.3.9",
        **{
            "x-delayed-retry-type": "failed",
            "x-delayed-retry-min": 500,
            "x-consumer-timeout": 120_000,
            "x-consumer-disconnected-timeout": 60_000,
        },
    )
    settings = before.compare(after).effective_queue_settings
    assert not settings.indeterminate
    assert [(row.setting, row.before.value, row.after.value) for row in settings.changed] == [
        ("consumer_disconnected_timeout", None, 60_000),
        ("consumer_timeout", None, 120_000),
        ("delayed_retry_max", None, 500),
        ("delayed_retry_min", None, 500),
        ("delayed_retry_type", None, "failed"),
        ("delivery_count_basis", "acquired", "failed"),
    ]
    assert all(row.before.status is ConfigurationStatus.NOT_APPLICABLE for row in settings.changed[:-1])
    assert (
        ConfigurationEvidence(ConfigurationSource.DERIVED, "retry_maximum_from_minimum", 500)
        in settings.changed[2].after.evidence
    )


def test_effective_quorum_settings_exclude_ineffective_retry_and_strategy_requests() -> None:
    exchange = {"x-dead-letter-exchange": "events"}
    requests = {**exchange, "x-dead-letter-strategy": "at-least-once", "x-delayed-retry-type": "all"}
    default = _delivery_capture("4.4.2", **exchange)
    fallback = _delivery_capture("4.4.2", **requests)
    enabled = _delivery_capture("4.4.2", **requests, **{"x-overflow": "reject-publish"})

    assert default.compare(fallback).effective_queue_settings.changed == ()
    settings = fallback.compare(enabled).effective_queue_settings
    assert [(row.setting, row.before.value, row.after.value) for row in settings.changed] == [
        ("effective_dead_letter_strategy", "at-most-once", "at-least-once"),
        ("overflow", "drop-head", "reject-publish"),
    ]
    assert (
        ConfigurationEvidence(ConfigurationSource.DERIVED, "at_least_once_fallback", "at-most-once")
        in settings.changed[0].before.evidence
    )


def test_effective_quorum_settings_require_shared_quorum_queues_and_retained_evidence() -> None:
    identity = NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER)
    queue = QueueNode(identity, "quorum", True)
    manual = ClusterAuditor.from_topology(
        ClusterTopology(frozenset(), frozenset({queue}), frozenset(), frozenset(), cluster_id=_CLUSTER)
    )
    known = _delivery_capture("4.4.2", **{"x-delivery-limit": 5})
    unsupported = _delivery_capture("4.1.0", **{"x-delivery-limit": 9})
    for capture, reason in (
        (manual, ConfigurationUncertainty.CONFIGURATION_NOT_CAPTURED),
        (unsupported, ConfigurationUncertainty.UNSUPPORTED_BROKER_VERSION),
    ):
        settings = known.compare(capture).effective_queue_settings
        assert settings.changed == ()
        (limit,) = (row for row in settings.unavailable if row.setting == "delivery_limit")
        assert limit.before.value == 5
        assert limit.after.uncertainties == (reason,)

    classic = ClusterAuditor(_capture(rabbitmq_version="4.4.2", queues=[_queue("worker", _VHOST)], bindings=[]))
    for before, after in ((classic, known), (known, classic)):
        settings = before.compare(after).effective_queue_settings
        assert settings.changed == settings.unavailable == ()


def test_effective_queue_settings_distinguish_unavailable_from_unset() -> None:
    definitions = _capture(
        rabbitmq_version="4.2.9",
        queues=[_queue("worker", _VHOST)],
        bindings=[],
        policies=[
            _policy(
                "retention",
                ".*",
                "queues",
                10,
                vhost=_VHOST,
                definition={"message-ttl": 100, "dead-letter-exchange": "parking"},
            )
        ],
    )
    possible = ClusterAuditor(definitions, queues=[_worker_observation(policy="retention")], exchanges=[])
    omitted = ClusterAuditor(definitions, queues=[_worker_observation()], exchanges=[])
    explicit_null = ClusterAuditor(definitions, queues=[_worker_observation(policy=None)], exchanges=[])

    uncertain = possible.compare(omitted).effective_queue_settings
    assert uncertain.changed == ()
    assert uncertain.indeterminate
    assert [(row.setting, row.after.status) for row in uncertain.unavailable] == [
        ("dead_letter_exchange", ConfigurationStatus.UNKNOWN),
        ("message_ttl_ms", ConfigurationStatus.UNKNOWN),
    ]
    assert uncertain.unavailable[-1].after.uncertainties == (ConfigurationUncertainty.POLICY_SELECTION_NOT_CAPTURED,)

    removed = possible.compare(explicit_null).effective_queue_settings
    assert not removed.indeterminate
    assert [(row.setting, row.after.status, row.after.value) for row in removed.changed] == [
        ("dead_letter_exchange", ConfigurationStatus.UNSET, None),
        ("message_ttl_ms", ConfigurationStatus.UNSET, None),
    ]


def test_effective_settings_keep_opaque_routes_unavailable() -> None:
    capture = ClusterAuditor(
        _capture(
            rabbitmq_version="4.3.8",
            queues=[_queue("worker", _VHOST, **{"x-dead-letter-exchange": "[redacted 1]"})],
            bindings=[],
        )
    )
    outcome = capture.compare(capture).effective_queue_settings
    assert outcome.changed == ()
    (unavailable,) = outcome.unavailable
    assert unavailable.setting == "dead_letter_exchange"
    assert unavailable.before.status is unavailable.after.status is ConfigurationStatus.UNKNOWN
    assert unavailable.before.value is unavailable.after.value is None
    assert "[redacted 1]" not in repr(outcome)


@pytest.mark.parametrize("queue_type", ["classic", "quorum"])
def test_effective_settings_keep_conflicting_dead_letter_sources_unavailable(queue_type: str) -> None:
    definitions = _capture(
        rabbitmq_version="4.3.8",
        vhosts=[_vhost(_VHOST, queue_type)],
        queues=[_queue("worker", _VHOST)],
        bindings=[],
        policies=[
            _policy("retention", ".*", "queues", 10, vhost=_VHOST, definition={"dead-letter-exchange": "parking"})
        ],
    )

    def capture(effective_exchange: str) -> ClusterAuditor:
        observation = _observed_queue(
            "worker",
            _VHOST,
            type=queue_type,
            arguments={"x-queue-type": queue_type},
            policy="retention",
            operator_policy=None,
            effective_policy_definition={"dead-letter-exchange": effective_exchange},
        )
        return ClusterAuditor(definitions, queues=[observation], exchanges=[])

    before = capture("parking")
    after = capture("different")
    outcome = before.compare(after).effective_queue_settings
    assert outcome.changed == ()
    unavailable = {row.setting: row for row in outcome.unavailable}
    if queue_type == "quorum":
        assert tuple(unavailable) == (
            "consumer_disconnected_timeout",
            "consumer_timeout",
            "dead_letter_exchange",
            "effective_dead_letter_strategy",
        )
        strategy = unavailable["effective_dead_letter_strategy"]
        assert strategy.before.value == "at-most-once"
        assert strategy.after.uncertainties == (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
    else:
        assert tuple(unavailable) == ("dead_letter_exchange",)
    row = unavailable["dead_letter_exchange"]
    assert row.before.value == "parking"
    assert row.after.status is ConfigurationStatus.UNKNOWN
    assert row.after.uncertainties == (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
    assert {item.value for item in row.after.evidence} == {"parking", "different"}
    assert not after.topology.edges
    transferred = before.compare(ClusterAuditor.from_topology(after.topology)).effective_queue_settings
    assert transferred.unavailable == outcome.unavailable


@pytest.mark.parametrize(
    ("queue_type", "argument", "setting", "observed_values", "expected_values"),
    [
        ("classic", "x-max-length-bytes", "max_length_bytes", (1024, 2048), (1024, 2048)),
        ("quorum", "x-max-length-bytes", "max_length_bytes", (1024, 2048), (1024, 2048)),
        ("stream", "x-max-length-bytes", "stream_max_length_bytes", (1024, 2048), (1024, 2048)),
        ("classic", "x-message-ttl", "message_ttl_ms", (1000, 2000), (1000, 2000)),
        ("quorum", "x-message-ttl", "message_ttl_ms", (1000, 2000), (1000, 2000)),
        ("quorum", "x-expires", "queue_expiry_ms", (3000, 4000), (3000, 4000)),
        ("stream", "x-max-age", "stream_max_age_ms", ("1D", "2D"), (86_400_000, 172_800_000)),
    ],
)
def test_effective_settings_compare_observed_arguments_when_definition_map_is_omitted(
    queue_type: str,
    argument: str,
    setting: str,
    observed_values: tuple[int | str, int | str],
    expected_values: tuple[int, int],
) -> None:
    def capture(observed: int | str, *, declared_arguments: dict[str, object] | None = None) -> ClusterAuditor:
        queue = _queue("worker", _VHOST, **(declared_arguments or {}))
        if declared_arguments is None:
            del queue["arguments"]
        definitions = _capture(
            rabbitmq_version="4.3.8", vhosts=[_vhost(_VHOST, queue_type)], queues=[queue], bindings=[]
        )
        observation = _observed_queue(
            "worker",
            _VHOST,
            type=queue_type,
            policy=None,
            operator_policy=None,
            arguments={"x-queue-type": queue_type, argument: observed},
        )
        return ClusterAuditor(definitions, queues=[observation], exchanges=[])

    before_value, after_value = observed_values
    before, after = capture(before_value), capture(after_value)
    comparison = before.compare(after).effective_queue_settings
    (row,) = comparison.changed
    assert row.setting == setting
    assert (row.before.value, row.after.value) == expected_values
    assert (
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, argument, before_value)
        in row.before.evidence
    )
    assert (
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, argument, after_value) in row.after.evidence
    )
    assert all(item.setting != setting for item in comparison.unavailable)

    empty_before = capture(before_value, declared_arguments={})
    empty_after = capture(after_value, declared_arguments={})
    assert empty_before.compare(empty_after).effective_queue_settings.changed == ()
    (cleared,) = before.compare(empty_after).effective_queue_settings.changed
    assert cleared.setting == setting
    assert cleared.after.status is ConfigurationStatus.UNSET
    assert cleared.after.evidence == ()

    declared = capture(after_value, declared_arguments={argument: before_value})
    (override,) = after.compare(declared).effective_queue_settings.changed
    assert override.setting == setting
    assert override.after.value == expected_values[0]
    assert ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, argument, before_value) in override.after.evidence


def test_effective_settings_compare_dlx_names_confirmed_by_exchange_declarations() -> None:
    def capture(name: str) -> ClusterAuditor:
        return ClusterAuditor(
            _capture(
                rabbitmq_version="4.3.8",
                queues=[_queue("worker", _VHOST, **{"x-dead-letter-exchange": name})],
                bindings=[],
                exchanges=[_exchange(name, _VHOST)],
            )
        )

    comparison = capture("orders://parking").compare(capture("orders://archive")).effective_queue_settings
    (change,) = comparison.changed
    assert change.setting == "dead_letter_exchange"
    assert (change.before.value, change.after.value) == ("orders://parking", "orders://archive")
    assert not comparison.indeterminate


def test_missing_section_and_selectors_are_indeterminate() -> None:
    data = _capture().model_dump(by_alias=True, exclude_unset=True)
    del data["bindings"]
    del data["queues"][0]["arguments"]
    before = ClusterAuditor(_capture(), queues=[_worker_observation(policy=None)], exchanges=[])
    after = ClusterAuditor(ClusterDefinitionsResponse.model_validate(data), queues=[], exchanges=[])
    report = before.compare(after, routing_contracts=[_contract()])

    assert report.bindings.indeterminate
    assert report.bindings.evidence.after == (ComparisonGap.BINDINGS_NOT_CAPTURED,)
    assert report.bindings.removed == ()
    assert report.queues.attributes[0].indeterminate_fields == ("arguments",)
    assert report.policy_selections.indeterminate
    assert report.policy_selections.changed == ()
    assert any(
        row.before.status is PolicySelectionStatus.NO_SELECTION
        and row.after.status is PolicySelectionStatus.NOT_CAPTURED
        for row in report.policy_selections.unavailable
    )
    (routing,) = report.routing_contracts
    assert routing.before.verdict is RoutingVerdict.SATISFIED
    assert routing.after.verdict is RoutingVerdict.UNDETERMINED
    assert routing.after.gaps == (ComparisonGap.BINDINGS_NOT_CAPTURED,)


def test_shovel_transfer_settings_change_independently_of_uri_credentials() -> None:
    value = {
        "src-uri": "amqp://test:before@worker",
        "src-queue": "source",
        "dest-uri": "amqp://archive",
        "dest-queue": "target",
        "src-prefetch-count": 1000,
        "src-consumer-args": {"x-stream-offset": "first"},
        "dest-add-forward-headers": False,
    }
    row = {"component": "shovel", "vhost": _VHOST, "name": "archive", "value": value}
    before = ClusterAuditor(_capture(parameters=[row]))
    after = ClusterAuditor(
        _capture(
            parameters=[
                dict(
                    row,
                    value={
                        **value,
                        "src-uri": "amqp://test:after@worker",
                        "src-prefetch-count": 50,
                        "src-consumer-args": {"x-stream-offset": "next"},
                        "dest-add-forward-headers": True,
                        "reconnect-delay": 0.5,
                    },
                )
            ]
        )
    )

    comparison = before.compare(after).shovels
    (change,) = comparison.attributes
    assert change.identity == NodeId(_VHOST, "archive", NodeKind.SHOVEL, _CLUSTER)
    assert change.changed_fields == (
        "dest-add-forward-headers",
        "reconnect-delay",
        "src-consumer-args",
        "src-prefetch-count",
    )
    assert not comparison.indeterminate


def test_absent_arguments_suppress_only_the_ambiguous_binding_group() -> None:
    unknown = _binding("events", "worker", vhost=_VHOST)
    del unknown["arguments"]
    redacted = _binding("events", "archive", "opaque", vhost=_VHOST, arguments={"token": "example-secret"})
    before = ClusterAuditor(_capture(bindings=[_binding("events", "worker", vhost=_VHOST), redacted]))
    after = ClusterAuditor(_capture(bindings=[unknown, _binding("events", "archive", "new", vhost=_VHOST)]))

    report = compare_captures(before, after)

    assert report.bindings.indeterminate
    assert report.bindings.removed == ()
    assert [edge.routing_key for edge in report.bindings.added] == ["new"]


def test_missing_headers_arguments_affect_only_the_publication_that_uses_them() -> None:
    headers = _exchange("matching", _VHOST, "headers")
    direct = _exchange("events", _VHOST)
    main = _binding("events", "worker", vhost=_VHOST)
    known = _binding("matching", "worker", vhost=_VHOST)
    unknown = {field: value for field, value in known.items() if field != "arguments"}
    before = ClusterAuditor(_capture(exchanges=[direct, headers], bindings=[main, known]))
    after = ClusterAuditor(_capture(exchanges=[direct, headers], bindings=[main, unknown]))
    worker_contract = _contract(_CLUSTER)
    headers_contract = RoutingContract(
        "Header exchange reaches worker",
        NodeId(_VHOST, "matching", NodeKind.EXCHANGE, _CLUSTER),
        "",
        worker_contract.conditions,
    )

    contracts = [headers_contract, worker_contract]
    headers_result, direct_result = before.compare(after, routing_contracts=contracts).routing_contracts

    assert headers_result.before.verdict is RoutingVerdict.SATISFIED
    assert headers_result.after.verdict is RoutingVerdict.UNDETERMINED
    assert headers_result.after.result is not None
    assert headers_result.after.result.issues == (
        RoutingIssue(NodeId(_VHOST, "matching", NodeKind.EXCHANGE, _CLUSTER), RoutingUncertainty.INCOMPLETE_BINDING),
    )
    assert direct_result.before == direct_result.after
    for auditor, expected in (
        (before, (headers_result.before.result, direct_result.before.result)),
        (after, (headers_result.after.result, direct_result.after.result)),
    ):
        assert auditor.evaluate_routing_contracts(contracts) == expected
        rebuilt = ClusterAuditor.from_topology(auditor.topology)
        assert rebuilt.audit(routing_contracts=contracts).routing_contracts == expected


def test_supplemented_exchange_is_not_a_declaration_removal() -> None:
    before = ClusterAuditor(_capture(exchanges=[], bindings=[_binding("amq.direct", "worker", vhost=_VHOST)]))
    after = ClusterAuditor(_capture(exchanges=[], bindings=[]))
    assert before.topology.exchanges
    assert not after.topology.exchanges

    report = before.compare(after)

    assert not report.exchanges.removed
    assert report.bindings.removed[0].source.name == "amq.direct"


def test_different_projections_compare_only_the_shared_vhosts() -> None:
    before = ClusterAuditor(_capture(vhosts=[_vhost(_VHOST), _vhost("external")]))
    after = ClusterAuditor(_capture(bindings=[]))
    external = RoutingContract(
        "Outside projection",
        NodeId("external", "events", NodeKind.EXCHANGE),
        "",
        (RoutingCondition.exactly(set()),),
    )
    result = before.compare(after, after_vhosts={_VHOST}, routing_contracts=[_contract(), external])

    assert result.vhosts.removed == ()
    assert result.vhosts.indeterminate
    assert result.bindings.indeterminate
    assert len(result.bindings.removed) == 2
    assert result.routing_contracts[0].after.verdict is RoutingVerdict.VIOLATED
    assert result.routing_contracts[1].after.gaps == (ComparisonGap.OUTSIDE_SHARED_SCOPE,)


def test_missing_identity_needs_explicit_mapping_and_rebases_contract_results() -> None:
    before = ClusterAuditor(_capture(None))
    after = ClusterAuditor(_capture())
    with pytest.raises(TopologyAnalysisError, match="cluster_id mapping is required"):
        before.compare(after)
    with pytest.raises(TopologyAnalysisError, match="cluster_id mapping is required"):
        before.compare(before)
    with pytest.raises(TopologyAnalysisError, match="mapping conflicts"):
        before.compare(after, cluster_id="other")

    result = before.compare(after, cluster_id=_CLUSTER, routing_contracts=[_contract(_CLUSTER)])
    assert result.cluster_id == _CLUSTER
    assert result.bindings == BindingComparison()
    assert result.routing_contracts[0].before == result.routing_contracts[0].after
    assert before.cluster_id is None
    assert before.compare(before, cluster_id="caller-assigned", routing_contracts=[_contract()]).cluster_id == (
        "caller-assigned"
    )


@pytest.mark.parametrize("mapping", [None, _CLUSTER, "other"])
def test_conflicting_cluster_ids_are_rejected_even_with_mapping(mapping: str | None) -> None:
    before = ClusterAuditor(_capture())
    after = ClusterAuditor(_capture("rabbitmq-cluster-id-other"))
    worker = NodeId(_VHOST, "worker", NodeKind.QUEUE)
    contract = PolicyContract("Byte ceiling", worker, (PolicyCondition.byte_limit_at_most(4_096),))
    with pytest.raises(TopologyAnalysisError, match="conflicting cluster IDs"):
        before.compare(after, cluster_id=mapping, policy_contracts=[contract])


def test_auditor_comparison_rejects_conflicting_ids_in_one_definitions_export() -> None:
    auditor = ClusterAuditor(
        _capture(
            global_parameters=[
                {"name": "internal_cluster_id", "value": _CLUSTER},
                {"name": "internal_cluster_id", "value": "synthetic-other-id"},
            ],
        )
    )
    with pytest.raises(TopologyAnalysisError, match="definitions contain conflicting cluster IDs") as caught:
        compare_captures(auditor, auditor, cluster_id=_CLUSTER)
    assert "synthetic-other-id" not in str(caught.value)


def test_topology_only_and_later_wire_model_mutation() -> None:
    definitions = _capture()
    before = ClusterAuditor(definitions)
    after = ClusterAuditor.from_topology(before.topology)
    later = ClusterAuditor(_capture(bindings=[]))
    expected = before.compare(later, routing_contracts=[_contract()])
    definitions.bindings.clear()
    definitions.exchanges.clear()

    assert expected.bindings.removed
    assert before.compare(later, routing_contracts=[_contract()]) == expected
    result = before.compare(after, routing_contracts=[_contract()])
    assert result.exchanges.evidence.after == (ComparisonGap.DEFINITIONS_NOT_CAPTURED,)
    assert result.bindings.removed == ()
    assert result.routing_contracts[0].after.gaps == (ComparisonGap.DEFINITIONS_NOT_CAPTURED,)
