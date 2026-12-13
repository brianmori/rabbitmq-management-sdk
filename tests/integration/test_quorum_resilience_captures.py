"""Replay quorum placement from RabbitMQ 4.2.9 and 4.3.8 captures."""

from pathlib import Path

import pytest

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.topology import QuorumFailureScenario, QuorumPlacement, QuorumResilienceComparisonRequest

pytestmark = pytest.mark.integration
_CAPTURES = Path(__file__).parent


@pytest.mark.parametrize(
    ("directory", "version", "queues", "exchanges", "broker", "queue_count"),
    [
        (
            "topology_profiles/replay/4.2.9",
            "4.2.9",
            "queues-get-all.json",
            "exchanges-get-all.json",
            "rabbit@rabbitmq-sa",
            10,
        ),
        (
            "topology_profiles/replay/4.2.9",
            "4.2.9",
            "queues-get-all-no-stats.json",
            "exchanges-get-all-no-stats.json",
            "rabbit@rabbitmq-sa",
            10,
        ),
        (
            "topology_profiles/captures/4.3.8/complex-topology",
            "4.3.8",
            "queues.json",
            "exchanges.json",
            "rabbit@profile-4-3-8",
            138,
        ),
    ],
)
def test_quorum_placement_and_single_node_loss_from_captures(
    directory: str, version: str, queues: str, exchanges: str, broker: str, queue_count: int
) -> None:
    capture = _CAPTURES / directory
    auditor = ClusterAuditor.from_files(
        capture / "full-export-definitions.json",
        queues_path=capture / queues,
        exchanges_path=capture / exchanges,
    )
    assert auditor.definitions.rabbitmq_version == version
    scenario = QuorumFailureScenario(failed_domains=("demo-zone",))
    report = auditor.audit(failure_domains={broker: "demo-zone"}, scenarios=[scenario], max_cycles=1).quorum_resilience

    assert len(report.queues) == queue_count
    for queue in report.queues:
        assert queue.queue.quorum_placement == QuorumPlacement((broker,), broker, (broker,))
        assert queue.required_majority == 1
        assert queue.theoretical_failure_tolerance == queue.observed_failure_margin == 0
        assert queue.observed_online_majority is True
    (concentration,) = report.brokers
    assert concentration.broker == broker
    assert concentration.member_queue_count == concentration.leader_queue_count == queue_count
    (loss,) = report.scenarios
    assert loss.affected_queues == concentration.member_queues == concentration.leader_queues
    for impact in loss.queues:
        assert impact.leader_failed is True
        assert impact.member_majority_after_failure is impact.observed_online_majority_after_failure is False
        assert impact.observed_failure_margin_after_failure == -1

    request = QuorumResilienceComparisonRequest(
        scenarios=[scenario],
        before_failure_domains={broker: "other-zone"},
        after_failure_domains={broker: "demo-zone"},
    )
    changes = auditor.compare(
        auditor, cluster_id=auditor.cluster_id or "fixture", quorum_resilience=request
    ).quorum_resilience
    assert changes is not None and changes.queues == ()
    assert len(changes.scenarios[0].queues) == queue_count
    assert all(row.member_majority_lost and row.observed_online_majority_lost for row in changes.scenarios[0].queues)
