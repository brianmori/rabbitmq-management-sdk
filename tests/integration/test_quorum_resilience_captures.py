"""Replay quorum placement from RabbitMQ 4.2, 4.3, and 4.4 captures."""

import json
import pickle
from pathlib import Path

import pytest

from rabbitmq_management_sdk import AuditCapture, ClusterAuditor
from rabbitmq_management_sdk.topology import (
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    QuorumFailureScenario,
    QuorumPlacement,
    QuorumPlacementDefault,
    QuorumResilienceComparisonRequest,
)

pytestmark = pytest.mark.integration
_CAPTURES = Path(__file__).parent


def test_credential_like_broker_default_is_masked_during_capture_replay() -> None:
    capture = AuditCapture.load(_CAPTURES / "topology_profiles/captures/4.4.2/quorum-failover/before.json")
    auditor = capture.to_auditor(quorum_placement_default=QuorumPlacementDefault("token=synthetic-marker"))
    report = auditor.audit()
    (queue,) = report.quorum_resilience.queues
    tag = queue.member_placement_tag
    assert tag.status is ConfigurationStatus.UNKNOWN and ConfigurationUncertainty.INVALID_VALUE in tag.uncertainties
    (evidence,) = tag.evidence
    assert evidence.source is ConfigurationSource.BROKER_DEFAULT and evidence.value == "[redacted]"
    assert "synthetic-marker" not in repr(report)
    assert b"synthetic-marker" not in pickle.dumps(report)
    assert b"synthetic-marker" not in pickle.dumps(auditor.topology)


def test_442_placement_tag_replay_preserves_intent_and_membership_with_unmapped_node(tmp_path: Path) -> None:
    fixture = _CAPTURES / "quorum-configuration/4.4.2/placement-tags.json"
    data = json.loads(fixture.read_text(encoding="utf-8"))
    paths = {key: tmp_path / f"{key}.json" for key in ("definitions", "queues", "exchanges")}
    for key, path in paths.items():
        path.write_text(json.dumps(data[key]), encoding="utf-8")
    auditor = ClusterAuditor.from_files(
        paths["definitions"], queues_path=paths["queues"], exchanges_path=paths["exchanges"]
    )
    (queue,) = auditor.audit().quorum_resilience.queues
    broker = "rabbit@captured-node"
    assert queue.queue.quorum_placement == QuorumPlacement((broker,), broker, (broker,))
    assert queue.member_placement_tag.value == "rack"
    assert {(item.source, item.value, item.policy_name) for item in queue.member_placement_tag.evidence} == {
        (ConfigurationSource.QUEUE_ARGUMENT, "az", None),
        (ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "az", None),
        (ConfigurationSource.REGULAR_POLICY, "region", "placement-regular"),
        (ConfigurationSource.OPERATOR_POLICY, "rack", "placement-operator"),
        (ConfigurationSource.EFFECTIVE_POLICY, "rack", None),
    }
    assert queue.placement_domains is not None and queue.placement_domains.groups == ()
    assert queue.placement_domains.unmapped_members == (broker,)
    assert queue.required_majority == 1 and queue.observed_online_majority is True


def test_captured_broker_fallback_supplied_with_synthetic_files_survives_topology_transfer(tmp_path: Path) -> None:
    path = tmp_path / "definitions.json"
    path.write_text(
        json.dumps(
            {
                "rabbitmq_version": "4.4.2",
                "policies": [],
                "parameters": [],
                "queues": [
                    {
                        "name": "q",
                        "vhost": "/",
                        "auto_delete": False,
                        "durable": True,
                        "arguments": {"x-queue-type": "quorum"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    auditor = ClusterAuditor.from_files(path, quorum_placement_default=QuorumPlacementDefault("az"))
    (queue,) = auditor.quorum_resilience().queues
    assert queue.member_placement_tag.value == "az"
    (evidence,) = queue.member_placement_tag.evidence
    assert evidence.source is ConfigurationSource.BROKER_DEFAULT
    assert evidence.key == "quorum_queue_member_placement_tag"
    replay = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert replay.audit().quorum_resilience == auditor.quorum_resilience()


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
