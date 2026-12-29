"""Replay sanitized RabbitMQ 4.2, 4.3, and 4.4 policy captures."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.shared.parser_fixtures import _queue, _vhost

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.exceptions import TopologyDefinitionsError, TopologyResourceSnapshotError
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse, QuorumQueueResponse
from rabbitmq_management_sdk.topology import (
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    ConfigurationValue,
    DeadLetterCoverageStatus,
    PolicyCondition,
    PolicyContract,
    PolicyId,
    PolicyKind,
    RoutingVerdict,
    StreamRetentionStatus,
)

pytestmark = pytest.mark.integration
_CAPTURES = Path(__file__).parent / "queue-limits"


@pytest.mark.parametrize("queue_type", ["classic", "quorum", "stream"])
@pytest.mark.parametrize("source", [ConfigurationSource.QUEUE_ARGUMENT, ConfigurationSource.OBSERVED_QUEUE_ARGUMENT])
@pytest.mark.parametrize(
    "byte_limit",
    [pytest.param(False, id="false"), pytest.param(True, id="true"), 0, 1, pytest.param(None, id="null")],
)
def test_captured_queue_byte_limit_preserves_wire_type(
    queue_type: str, source: ConfigurationSource, byte_limit: int | bool | None, tmp_path: Path
) -> None:
    queue = _queue("worker", "/", **{"x-queue-type": queue_type, "x-max-length-bytes": byte_limit})
    observations = []
    if source is ConfigurationSource.OBSERVED_QUEUE_ARGUMENT:
        observations.append(
            {
                **queue,
                "type": queue_type,
                "exclusive": False,
                "node": "rabbit@a",
                "state": "running",
                "policy": None,
                "operator_policy": None,
            }
        )
        del queue["arguments"]
    definitions = {
        "rabbitmq_version": "4.3.8",
        "vhosts": [_vhost("/", queue_type)],
        "queues": [queue],
        "policies": [],
        "parameters": [],
    }
    definitions_path, queues_path, exchanges_path = (
        tmp_path / f"{section}.json" for section in ("definitions", "queues", "exchanges")
    )
    definitions_path.write_text(json.dumps(definitions), encoding="utf-8")
    queues_path.write_text(json.dumps(observations), encoding="utf-8")
    exchanges_path.write_text("[]", encoding="utf-8")

    if isinstance(byte_limit, bool):
        error_type = (
            TopologyDefinitionsError if source is ConfigurationSource.QUEUE_ARGUMENT else TopologyResourceSnapshotError
        )
        with pytest.raises(error_type) as error:
            ClusterAuditor.from_files(definitions_path, queues_path=queues_path, exchanges_path=exchanges_path)
        cause = error.value.__cause__
        assert isinstance(cause, ValidationError)
        (issue,) = cause.errors()
        assert issue["loc"][-1] == "x-max-length-bytes"
        assert issue["input"] is byte_limit
        return

    auditor = ClusterAuditor.from_files(definitions_path, queues_path=queues_path, exchanges_path=exchanges_path)
    (queue_node,) = auditor.topology.queues
    contract = PolicyContract("byte ceiling", queue_node.id, (PolicyCondition.byte_limit_at_most(byte_limit or 0),))
    (result,) = auditor.evaluate_policy_contracts([contract])
    setting = result.conditions[0].evidence
    assert isinstance(setting, ConfigurationValue)
    assert setting.evidence == (ConfigurationEvidence(source, "x-max-length-bytes", byte_limit),)
    if byte_limit is None:
        assert setting.status is ConfigurationStatus.UNKNOWN
        assert setting.uncertainties == (ConfigurationUncertainty.CAPTURED_NULL,)
        assert result.verdict is RoutingVerdict.UNDETERMINED
    else:
        assert setting.status is ConfigurationStatus.KNOWN
        assert type(setting.value) is int and setting.value == byte_limit
        assert result.verdict is RoutingVerdict.SATISFIED


@pytest.mark.parametrize("version", ["4.2.9", "4.3.8", "4.4.2"])
def test_queue_limits_from_sanitized_capture(version: str, tmp_path: Path) -> None:
    capture = json.loads((_CAPTURES / f"rmq-{version}.json").read_text(encoding="utf-8"))
    for section in ("definitions", "queues", "exchanges"):
        (tmp_path / f"{section}.json").write_text(json.dumps(capture[section]), encoding="utf-8")
    auditor = ClusterAuditor.from_files(
        tmp_path / "definitions.json",
        queues_path=tmp_path / "queues.json",
        exchanges_path=tmp_path / "exchanges.json",
    )

    history, orders, work = auditor.queue_limits()
    assert [row.queue.name for row in (history, orders, work)] == ["history", "orders", "work"]
    assert all(row.configuration.broker_version == version for row in (history, orders, work))
    assert orders.configuration.max_length.value == 2
    assert orders.configuration.message_ttl_ms.value == 60_000
    assert orders.configuration.queue_expiry_ms.status == ConfigurationStatus.UNSET
    assert orders.configuration.overflow.value == "drop-head"
    assert work.configuration.overflow == auditor.quorum_delivery_configuration()[0].configuration.overflow
    assert work.configuration.overflow.value == "drop-head"
    assert work.configuration.queue_expiry_ms.value == 600_000
    assert work.dead_letter_coverage.status == DeadLetterCoverageStatus.NO_DESTINATION
    assert history.configuration.stream_max_age_ms.value == 7_200_000
    assert history.configuration.stream_max_length_bytes.value == 2_000_000
    assert history.configuration.max_length_bytes.status == ConfigurationStatus.NOT_APPLICABLE
    assert {
        item.policy_name for item in history.configuration.stream_max_length_bytes.evidence if item.policy_name
    } == {
        "history-policies",
        "history-operator-policies",
    }
    assert ConfigurationSource.EFFECTIVE_POLICY in {
        item.source for item in history.configuration.stream_max_length_bytes.evidence
    }
    (retention,) = auditor.stream_retention()
    assert retention.queue == history.queue
    assert retention.status == StreamRetentionStatus.CONFIGURED
    assert retention.stream_max_age_ms == history.configuration.stream_max_age_ms
    assert retention.stream_max_length_bytes == history.configuration.stream_max_length_bytes
    segment_size = retention.stream_max_segment_size_bytes
    assert segment_size.status == ConfigurationStatus.UNKNOWN
    assert segment_size.evidence == ()
    assert segment_size.uncertainties == (ConfigurationUncertainty.STREAM_CREATION_CONFIGURATION_NOT_CAPTURED,)
    operator = PolicyId(orders.queue.vhost, "orders-operator-policies", PolicyKind.OPERATOR, auditor.cluster_id)
    contract = PolicyContract(
        "Orders byte cap",
        orders.queue,
        (PolicyCondition.selects_policy(operator), PolicyCondition.byte_limit_at_most(2_048)),
    )
    report = auditor.audit(policy_contracts=[contract])
    assert report.queue_limits == (history, orders, work)
    assert report.stream_retention == (retention,)
    (result,) = report.policy_contracts
    assert result.verdict == RoutingVerdict.SATISFIED
    assert result.conditions[1].evidence == orders.configuration.max_length_bytes


@pytest.mark.parametrize("version", ["4.2.9", "4.3.8", "4.4.2"])
def test_stream_declaration_survives_broad_ineligible_policies(version: str, tmp_path: Path) -> None:
    """Project the captured stream with the non-stream policies widened to all queues."""
    definitions = json.loads((_CAPTURES / f"rmq-{version}.json").read_bytes())["definitions"]
    definitions["queues"] = [q for q in definitions["queues"] if q["name"] == "history"]
    definitions["policies"] = [p for p in definitions["policies"] if p["name"] == "work-policies"]
    definitions["parameters"] = [p for p in definitions["parameters"] if p["name"] == "orders-operator-policies"]
    for policy in (definitions["policies"][0], definitions["parameters"][0]["value"]):
        policy["apply-to"] = "queues"
        policy["pattern"] = ".*"
    path = tmp_path / "definitions.json"
    path.write_text(json.dumps(definitions), encoding="utf-8")

    auditor = ClusterAuditor.from_files(path)
    (history,) = auditor.stream_retention()
    assert history.stream_max_age_ms.value == 1_800_000
    assert history.stream_max_length_bytes.value == 1_000_000
    assert auditor.dead_letter_coverage()[0].status is DeadLetterCoverageStatus.NOT_APPLICABLE
    assert not auditor.topology.edges


@pytest.mark.parametrize("version", ["4.2.9", "4.3.8", "4.4.2"])
def test_replay_recovers_quorum_limits_from_observations(version: str, tmp_path: Path) -> None:
    capture = json.loads((_CAPTURES / f"rmq-{version}.json").read_text(encoding="utf-8"))
    observed_work = next(row for row in capture["queues"] if row["name"] == "work")
    assert observed_work["arguments"]["x-message-ttl"] == 80_000
    assert observed_work["arguments"]["x-expires"] == 600_000
    arguments = QueueResponse.model_validate(observed_work).arguments
    assert isinstance(arguments, QuorumQueueResponse)
    assert arguments.model_dump(by_alias=True, exclude_unset=True)["x-message-ttl"] == 80_000
    assert arguments.model_dump(by_alias=True, exclude_unset=True)["x-expires"] == 600_000

    definitions = capture["definitions"]
    worker = next(row for row in definitions["queues"] if row["name"] == "work")
    del worker["arguments"]
    definitions["vhosts"] = [{"name": worker["vhost"], "metadata": {"default_queue_type": "quorum"}}]
    for section in ("definitions", "queues", "exchanges"):
        (tmp_path / f"{section}.json").write_text(json.dumps(capture[section]), encoding="utf-8")
    auditor = ClusterAuditor.from_files(
        tmp_path / "definitions.json", queues_path=tmp_path / "queues.json", exchanges_path=tmp_path / "exchanges.json"
    )
    work = next(row for row in auditor.queue_limits() if row.queue.name == "work")
    (result,) = auditor.evaluate_policy_contracts(
        [
            PolicyContract("Observed byte limit", work.queue, (PolicyCondition.byte_limit_at_most(8_192),)),
        ]
    )
    assert result.verdict == RoutingVerdict.SATISFIED
    assert work.configuration.max_length_bytes.value == 8_192
    assert any(
        entry.source == ConfigurationSource.OBSERVED_QUEUE_ARGUMENT
        for entry in work.configuration.max_length_bytes.evidence
    )
    assert work.configuration.message_ttl_ms.value == 50_000
    assert ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-message-ttl", 80_000) in (
        work.configuration.message_ttl_ms.evidence
    )
    assert work.configuration.queue_expiry_ms.value == 600_000
    assert work.configuration.queue_expiry_ms.evidence == (
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-expires", 600_000),
    )
