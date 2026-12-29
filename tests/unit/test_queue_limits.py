"""Verify queue-specific precedence and capture uncertainty offline."""

import pickle

import pytest
from pydantic import ValidationError
from tests.shared.parser_fixtures import _observed_queue, _policy, _queue, _response, _vhost

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import (
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    DeadLetterCoverageStatus,
    NodeId,
    NodeKind,
    QueueLimits,
    StreamRetentionStatus,
    StreamSegmentSize,
)

pytestmark = pytest.mark.unit


def _audit(
    queue_type: str,
    *,
    arguments: dict[str, object] | None = None,
    regular: dict[str, object] | None = None,
    operator: dict[str, object] | None = None,
    observed_fields: dict[str, object] | None = None,
    version: str | None = "4.3.8",
    omit_arguments: bool = False,
) -> ClusterAuditor:
    scope = {"classic": "classic_queues", "quorum": "quorum_queues", "stream": "streams"}[queue_type]
    queue = _queue("work", "v", **{"x-queue-type": queue_type, **(arguments or {})})
    if omit_arguments:
        del queue["arguments"]
    definitions = _response(
        rabbitmq_version=version,
        vhosts=[_vhost("v", queue_type)] if omit_arguments else [],
        queues=[queue],
        policies=[_policy("regular", ".*", scope, 1, vhost="v", definition=regular)] if regular is not None else [],
        parameters=[
            {
                "component": "operator_policy",
                "vhost": "v",
                "name": "operator",
                "value": {"pattern": ".*", "apply-to": scope, "definition": operator},
            }
        ]
        if operator is not None
        else [],
    )
    if observed_fields is None:
        return ClusterAuditor(definitions)
    fields = {"type": queue_type, "arguments": {"x-queue-type": queue_type}} | observed_fields
    observation = _observed_queue("work", "v", **fields)
    return ClusterAuditor(definitions, queues=[observation], exchanges=[])


def _one(auditor: ClusterAuditor) -> QueueLimits:
    (result,) = auditor.queue_limits()
    return result


@pytest.mark.parametrize("version", ["4.2.9", "4.3.8", "4.4.2"])
def test_classic_policy_minimum_and_argument_overflow(version: str) -> None:
    auditor = _audit(
        "classic",
        arguments={"x-max-length": 10, "x-max-length-bytes": 1024, "x-message-ttl": 3000, "x-overflow": "drop-head"},
        regular={"max-length": 3, "message-ttl": 4000, "overflow": "reject-publish"},
        operator={"max-length": 2, "max-length-bytes": 512},
        observed_fields={
            "policy": "regular",
            "operator_policy": "operator",
            "effective_policy_definition": {
                "max-length": 2,
                "max-length-bytes": 512,
                "message-ttl": 4000,
                "overflow": "reject-publish",
            },
        },
        version=version,
    )
    config = _one(auditor).configuration

    assert config.broker_version == version
    assert config.max_length.value == 2
    assert config.max_length_bytes.value == 512
    assert config.message_ttl_ms.value == 3000
    assert config.queue_expiry_ms.status == ConfigurationStatus.UNSET
    assert config.overflow.value == "drop-head"
    assert config.stream_max_age_ms.status == ConfigurationStatus.NOT_APPLICABLE
    assert config.stream_max_length_bytes.status == ConfigurationStatus.NOT_APPLICABLE
    assert config.stream_max_segment_size_bytes.status == ConfigurationStatus.NOT_APPLICABLE
    assert config.stream_initial_offset.status == ConfigurationStatus.NOT_APPLICABLE
    assert set(config.max_length.evidence) == {
        ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-max-length", 10),
        ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "max-length", 3, "regular"),
        ConfigurationEvidence(ConfigurationSource.OPERATOR_POLICY, "max-length", 2, "operator"),
        ConfigurationEvidence(ConfigurationSource.EFFECTIVE_POLICY, "max-length", 2),
    }


def test_quorum_shares_overflow_and_dlx_evidence_through_report_and_graph_transfer() -> None:
    auditor = _audit(
        "quorum",
        arguments={"x-overflow": "reject-publish", "x-expires": 8000, "x-dead-letter-exchange": ""},
        regular={"overflow": "reject-publish-dlx", "expires": 6000},
        operator={"expires": 4000},
        observed_fields={"policy": "regular", "operator_policy": "operator"},
    )
    report = auditor.audit()
    (result,) = report.queue_limits
    assert result.configuration.overflow is report.quorum_delivery_configuration[0].configuration.overflow
    assert result.configuration.overflow.value == "drop-head"
    assert result.configuration.queue_expiry_ms.value == 4000
    assert result.dead_letter_coverage is report.dead_letter_coverage[0]
    assert result.dead_letter_coverage.status == DeadLetterCoverageStatus.MISSING_EXCHANGE
    assert result.dead_letter_coverage.dead_letter_exchange is not None
    assert result.dead_letter_coverage.dead_letter_exchange.name == ""
    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert restored.queue_limits() == auditor.queue_limits() == (result,)


@pytest.mark.parametrize(
    "version, reason",
    [
        ("4.2.9", None),
        ("4.3.6", None),
        ("4.4.2", None),
        (None, ConfigurationUncertainty.BROKER_VERSION_NOT_CAPTURED),
        ("4.5.0", ConfigurationUncertainty.UNSUPPORTED_BROKER_VERSION),
    ],
)
def test_observed_quorum_durations_use_policy_minima_and_keep_evidence(
    version: str | None, reason: ConfigurationUncertainty | None
) -> None:
    auditor = _audit(
        "quorum",
        regular={"message-ttl": 900, "expires": 8000},
        operator={"message-ttl": 800, "expires": 4000},
        observed_fields={
            "policy": "regular",
            "operator_policy": "operator",
            "arguments": {"x-queue-type": "quorum", "x-message-ttl": 0, "x-expires": 6000},
        },
        omit_arguments=True,
        version=version,
    )
    (result,) = auditor.queue_limits()
    config = result.configuration
    assert config.message_ttl_ms.value == (0 if reason is None else None)
    assert config.queue_expiry_ms.value == (4000 if reason is None else None)
    expected_uncertainties = () if reason is None else (reason,)
    assert config.message_ttl_ms.uncertainties == config.queue_expiry_ms.uncertainties == expected_uncertainties
    assert set(config.message_ttl_ms.evidence) == {
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-message-ttl", 0),
        ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "message-ttl", 900, "regular"),
        ConfigurationEvidence(ConfigurationSource.OPERATOR_POLICY, "message-ttl", 800, "operator"),
    }
    assert set(config.queue_expiry_ms.evidence) == {
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-expires", 6000),
        ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "expires", 8000, "regular"),
        ConfigurationEvidence(ConfigurationSource.OPERATOR_POLICY, "expires", 4000, "operator"),
    }
    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert restored.queue_limits() == auditor.audit().queue_limits == (result,)


@pytest.mark.parametrize("key", ["x-message-ttl", "x-expires"])
@pytest.mark.parametrize("value", [False, True], ids=["false", "true"])
def test_quorum_observation_rejects_boolean_durations(key: str, value: bool) -> None:
    with pytest.raises(ValidationError) as caught:
        _observed_queue("work", "v", arguments={"x-queue-type": "quorum", key: value})

    (error,) = caught.value.errors()
    assert error["loc"][-1] == key
    assert error["input"] is value


@pytest.mark.parametrize("observed_type", ["quorum", "classic"])
def test_quorum_duration_fallback_requires_matching_argument_type(observed_type: str) -> None:
    config = _one(
        _audit(
            "quorum",
            omit_arguments=True,
            observed_fields={
                "arguments": {"x-queue-type": observed_type, "x-message-ttl": 1000, "x-expires": 2000},
                "policy": None,
                "operator_policy": None,
            },
        )
    ).configuration
    if observed_type == "quorum":
        assert config.message_ttl_ms.value == 1000
        assert config.queue_expiry_ms.value == 2000
    else:
        for setting in (config.message_ttl_ms, config.queue_expiry_ms):
            assert setting.status is ConfigurationStatus.UNKNOWN
            assert setting.uncertainties == (ConfigurationUncertainty.ARGUMENTS_NOT_CAPTURED,)
            assert setting.evidence == ()


@pytest.mark.parametrize("observed_fields", [None, {}, {"operator_policy": None}])
def test_uncaptured_policy_selection_does_not_establish_a_limit(observed_fields: dict[str, object] | None) -> None:
    config = _one(
        _audit("classic", arguments={"x-max-length": 10}, regular={"max-length": 3}, observed_fields=observed_fields)
    ).configuration
    assert config.max_length.uncertainties == (ConfigurationUncertainty.POLICY_SELECTION_NOT_CAPTURED,)
    assert config.max_length.evidence == (
        ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-max-length", 10),
    )
    assert config.max_length_bytes.status == ConfigurationStatus.UNSET


def test_merged_policy_observation_can_fill_gaps_and_expose_conflict() -> None:
    config = _one(
        _audit(
            "classic",
            regular={"max-length": 9, "max-length-bytes": 100},
            operator={"max-length-bytes": 50},
            observed_fields={
                "policy": "regular",
                "effective_policy_definition": {"max-length": 9, "max-length-bytes": 110},
            },
        )
    ).configuration
    assert config.max_length.value == 9
    assert config.max_length_bytes.uncertainties == (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
    assert {item.value for item in config.max_length_bytes.evidence} == {100, 110}


def test_omitted_sections_and_arguments_remain_distinct_from_empty_sections() -> None:
    minimal = {
        "rabbitmq_version": "4.2.9",
        "vhosts": [_vhost("v")],
        "queues": [{"name": "q", "vhost": "v", "durable": True, "auto_delete": False}],
    }
    missing = _one(ClusterAuditor(ClusterDefinitionsResponse.model_validate(minimal))).configuration
    assert set(missing.max_length.uncertainties) == {
        ConfigurationUncertainty.ARGUMENTS_NOT_CAPTURED,
        ConfigurationUncertainty.POLICY_DEFINITIONS_NOT_CAPTURED,
        ConfigurationUncertainty.OPERATOR_POLICY_DEFINITIONS_NOT_CAPTURED,
    }
    complete = {**minimal, "policies": [], "parameters": [], "queues": [_queue("q", "v")]}
    captured = _one(ClusterAuditor(ClusterDefinitionsResponse.model_validate(complete))).configuration
    assert captured.max_length.status == ConfigurationStatus.UNSET
    assert captured.overflow.value == "drop-head"
    assert captured.overflow.evidence == (
        ConfigurationEvidence(ConfigurationSource.BROKER_DEFAULT, "overflow", "drop-head"),
    )


def test_zero_null_and_invalid_expiry_are_distinct() -> None:
    config = _one(
        _audit("classic", arguments={"x-message-ttl": 0, "x-expires": 0, "x-max-length": 0, "x-max-length-bytes": None})
    ).configuration
    assert config.message_ttl_ms.value == config.max_length.value == 0
    assert config.max_length_bytes.uncertainties == (ConfigurationUncertainty.CAPTURED_NULL,)
    assert config.max_length_bytes.evidence[0].value is None
    assert config.queue_expiry_ms.uncertainties == (ConfigurationUncertainty.INVALID_VALUE,)
    assert config.queue_expiry_ms.evidence[0].value == 0


@pytest.mark.parametrize("observed_fields", [None, {}, {"policy": "", "operator_policy": ""}])
def test_ineligible_policies_leave_stream_retention_intact_without_selectors(
    observed_fields: dict[str, object] | None,
) -> None:
    auditor = _audit(
        "stream",
        arguments={"x-max-length-bytes": 500},
        regular={"message-ttl": 1000, "max-length-bytes": 100, "max-age": "1D"},
        operator={"max-length": 1, "max-length-bytes": 50},
        observed_fields=observed_fields,
    )
    (row,) = auditor.stream_retention()
    assert row.status is StreamRetentionStatus.CONFIGURED
    assert row.stream_max_age_ms.status is ConfigurationStatus.UNSET
    assert row.stream_max_length_bytes.value == 500
    assert row.stream_max_length_bytes.evidence == (
        ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-max-length-bytes", 500),
    )


@pytest.mark.parametrize("operator", [False, True])
def test_eligible_stream_policy_still_needs_selection_evidence(operator: bool) -> None:
    eligible: dict[str, object] = {"max-length-bytes": 100}
    excluded: dict[str, object] = {"max-length-bytes": 50, "message-ttl": 1000}
    auditor = _audit(
        "stream",
        arguments={"x-max-length-bytes": 500},
        regular=excluded if operator else eligible,
        operator=eligible if operator else excluded,
    )
    (row,) = auditor.stream_retention()
    assert row.status is StreamRetentionStatus.INDETERMINATE
    reason = (
        ConfigurationUncertainty.OPERATOR_POLICY_SELECTION_NOT_CAPTURED
        if operator
        else ConfigurationUncertainty.POLICY_SELECTION_NOT_CAPTURED
    )
    assert row.stream_max_length_bytes.uncertainties == (reason,)


@pytest.mark.parametrize("age, milliseconds", [("1M", 2_592_000_000), ("1m", 60_000), ("7D", 604_800_000)])
def test_stream_policy_replaces_argument_and_keeps_broker_age_units(age: str, milliseconds: int) -> None:
    config = _one(
        _audit(
            "stream",
            arguments={"x-max-age": "1s", "x-max-length-bytes": 100},
            regular={"max-age": age, "max-length-bytes": 900},
            operator={"max-length-bytes": 400},
            observed_fields={"policy": "regular", "operator_policy": "operator"},
        )
    ).configuration
    assert config.stream_max_age_ms.value == milliseconds
    assert config.stream_max_length_bytes.value == 400
    assert ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "max-age", age, "regular") in (
        config.stream_max_age_ms.evidence
    )
    for setting in (
        config.max_length,
        config.max_length_bytes,
        config.message_ttl_ms,
        config.queue_expiry_ms,
        config.overflow,
    ):
        assert setting.status == ConfigurationStatus.NOT_APPLICABLE


@pytest.mark.parametrize("version", ["4.2.9", "4.3.8", "4.4.2"])
def test_stream_retention_keeps_known_age_when_policy_byte_limits_conflict(version: str) -> None:
    auditor = _audit(
        "stream",
        arguments={"x-max-length-bytes": 1_000_000},
        regular={"max-age": "7D", "max-length-bytes": 2_000_000},
        observed_fields={
            "policy": "regular",
            "operator_policy": None,
            "effective_policy_definition": {"max-age": "7D", "max-length-bytes": 3_000_000},
        },
        version=version,
    )
    (retention,) = auditor.stream_retention()
    assert retention.status == StreamRetentionStatus.CONFIGURED
    assert retention.stream_max_age_ms.status == ConfigurationStatus.KNOWN
    assert retention.stream_max_age_ms.value == 604_800_000
    size = retention.stream_max_length_bytes
    assert size.status == ConfigurationStatus.UNKNOWN
    assert size.value is None
    assert size.uncertainties == (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
    assert set(size.evidence) == {
        ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-max-length-bytes", 1_000_000),
        ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "max-length-bytes", 2_000_000, "regular"),
        ConfigurationEvidence(ConfigurationSource.EFFECTIVE_POLICY, "max-length-bytes", 3_000_000),
    }


@pytest.mark.parametrize("age", ["0h", "7d", "1ms", "4"])
def test_invalid_stream_age_is_unknown(age: str) -> None:
    config = _one(_audit("stream", arguments={"x-max-age": age})).configuration
    assert config.stream_max_age_ms.uncertainties == (ConfigurationUncertainty.INVALID_VALUE,)
    assert config.stream_max_age_ms.evidence[0].value == age


@pytest.mark.parametrize(
    "arguments,age_status,bytes_status,status",
    [
        (
            {"x-max-age": "7D", "x-max-length-bytes": None},
            ConfigurationStatus.KNOWN,
            ConfigurationStatus.UNKNOWN,
            StreamRetentionStatus.CONFIGURED,
        ),
        (
            {"x-max-length-bytes": 0},
            ConfigurationStatus.UNSET,
            ConfigurationStatus.KNOWN,
            StreamRetentionStatus.CONFIGURED,
        ),
        ({}, ConfigurationStatus.UNSET, ConfigurationStatus.UNSET, StreamRetentionStatus.MISSING),
        (
            {"x-max-age": None},
            ConfigurationStatus.UNKNOWN,
            ConfigurationStatus.UNSET,
            StreamRetentionStatus.INDETERMINATE,
        ),
    ],
)
def test_stream_retention_classifies_resolved_settings_without_losing_evidence(
    arguments: dict[str, object],
    age_status: ConfigurationStatus,
    bytes_status: ConfigurationStatus,
    status: StreamRetentionStatus,
) -> None:
    auditor = _audit("stream", arguments=arguments)
    (result,) = auditor.stream_retention()
    config = _one(auditor).configuration
    assert result.status == status
    assert result.stream_max_age_ms is config.stream_max_age_ms
    assert result.stream_max_age_ms.status == age_status
    assert result.stream_max_length_bytes is config.stream_max_length_bytes
    assert result.stream_max_length_bytes.status == bytes_status


@pytest.mark.parametrize("declared_size", [None, 100_000_000])
def test_stream_retention_keeps_current_policy_segment_evidence_without_claiming_it_applied(
    declared_size: int | None,
) -> None:
    policy = {"max-age": "7D", "stream-max-segment-size-bytes": 50_000_000}
    auditor = _audit(
        "stream",
        arguments={"x-stream-max-segment-size-bytes": declared_size} if declared_size is not None else {},
        regular=policy,
        observed_fields={"policy": "regular", "operator_policy": None, "effective_policy_definition": policy},
    )
    (result,) = auditor.stream_retention()
    assert result.status == StreamRetentionStatus.CONFIGURED
    assert result.stream_max_age_ms.value == 604_800_000
    assert result.stream_max_age_ms.status == ConfigurationStatus.KNOWN
    assert result.stream_max_length_bytes.status == ConfigurationStatus.UNSET
    segment_size = result.stream_max_segment_size_bytes
    assert segment_size is _one(auditor).configuration.stream_max_segment_size_bytes
    assert segment_size.status == ConfigurationStatus.UNKNOWN
    assert segment_size.value is None
    assert segment_size.uncertainties == (ConfigurationUncertainty.STREAM_CREATION_CONFIGURATION_NOT_CAPTURED,)
    expected = {
        ConfigurationEvidence(
            ConfigurationSource.REGULAR_POLICY, "stream-max-segment-size-bytes", 50_000_000, "regular"
        ),
        ConfigurationEvidence(ConfigurationSource.EFFECTIVE_POLICY, "stream-max-segment-size-bytes", 50_000_000),
    }
    if declared_size is not None:
        expected.add(
            ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-stream-max-segment-size-bytes", declared_size)
        )
    assert set(segment_size.evidence) == expected


def test_stream_retention_uses_resolved_types_and_full_identity_order_after_graph_transfer() -> None:
    auditor = ClusterAuditor(
        _response(
            rabbitmq_version="4.2.9",
            global_parameters=[{"name": "internal_cluster_id", "value": "stream-cluster"}],
            vhosts=[_vhost("b", "stream"), _vhost("a")],
            queues=[
                _queue("history", "b", **{"x-stream-max-segment-size-bytes": 100_000_000}),
                _queue("classic", "b", **{"x-queue-type": "classic"}),
                _queue("quorum", "b", **{"x-queue-type": "quorum"}),
                _queue("history", "a", **{"x-queue-type": "stream", "x-max-age": "7D"}),
            ],
        )
    )
    explicit, defaulted = auditor.stream_retention()
    assert explicit.queue == NodeId("a", "history", NodeKind.QUEUE, cluster_id="stream-cluster")
    assert defaulted.queue == NodeId("b", "history", NodeKind.QUEUE, cluster_id="stream-cluster")
    assert explicit.status == StreamRetentionStatus.CONFIGURED
    assert defaulted.status == StreamRetentionStatus.MISSING
    segment_size = defaulted.stream_max_segment_size_bytes
    assert segment_size.status == ConfigurationStatus.UNKNOWN
    assert segment_size.evidence == (
        ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-stream-max-segment-size-bytes", 100_000_000),
    )
    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert restored.stream_retention() == auditor.audit().stream_retention == (explicit, defaulted)


def test_stream_retention_keeps_observed_segment_argument_when_declaration_arguments_are_omitted() -> None:
    queue = _queue("history", "v")
    del queue["arguments"]
    definitions = _response(rabbitmq_version="4.3.8", vhosts=[_vhost("v", "stream")], queues=[queue])
    observed = _observed_queue(
        "history",
        "v",
        type="stream",
        arguments={"x-queue-type": "stream", "x-stream-max-segment-size-bytes": 100_000_000},
    )
    (result,) = ClusterAuditor(definitions, queues=[observed], exchanges=[]).stream_retention()
    assert result.status == StreamRetentionStatus.MISSING
    assert result.stream_max_age_ms.status == ConfigurationStatus.UNSET
    assert result.stream_max_segment_size_bytes.status == ConfigurationStatus.UNKNOWN
    assert isinstance(result.stream_max_segment_size_bytes, StreamSegmentSize)
    assert result.stream_max_segment_size_bytes.declared_argument.uncertainties == (
        ConfigurationUncertainty.ARGUMENTS_NOT_CAPTURED,
    )
    assert result.stream_max_segment_size_bytes.observed_argument.value == 100_000_000
    assert result.stream_max_segment_size_bytes.evidence == (
        ConfigurationEvidence(
            ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-stream-max-segment-size-bytes", 100_000_000
        ),
    )


@pytest.mark.parametrize("value", [False, True, 1.0, "1"])
def test_stream_observation_rejects_coerced_segment_sizes(value: object) -> None:
    with pytest.raises(ValidationError, match="x-stream-max-segment-size-bytes"):
        _observed_queue(
            "history",
            "v",
            type="stream",
            arguments={"x-queue-type": "stream", "x-stream-max-segment-size-bytes": value},
        )


def test_segment_size_retains_both_arguments_and_current_policy_without_inferring_creation_size() -> None:
    key = "x-stream-max-segment-size-bytes"
    policy: dict[str, object] = {"stream-max-segment-size-bytes": 25_000_000}
    auditor = _audit(
        "stream",
        arguments={key: 100_000_000},
        regular=policy,
        observed_fields={
            "policy": "regular",
            "effective_policy_definition": policy,
            "arguments": {"x-queue-type": "stream", key: 50_000_000},
        },
    )
    (stream,) = auditor.stream_retention()
    setting = stream.stream_max_segment_size_bytes
    assert isinstance(setting, StreamSegmentSize)
    assert setting.status is ConfigurationStatus.UNKNOWN and setting.value is None
    assert setting.arguments_conflict
    assert ConfigurationUncertainty.CONFLICTING_EVIDENCE in setting.uncertainties
    assert setting.declared_argument.value == 100_000_000
    assert setting.observed_argument.value == 50_000_000
    assert {item.source: item.value for item in setting.evidence} == {
        ConfigurationSource.QUEUE_ARGUMENT: 100_000_000,
        ConfigurationSource.OBSERVED_QUEUE_ARGUMENT: 50_000_000,
        ConfigurationSource.REGULAR_POLICY: 25_000_000,
        ConfigurationSource.EFFECTIVE_POLICY: 25_000_000,
    }
    assert stream.status is StreamRetentionStatus.MISSING


@pytest.mark.parametrize("value", [None, -1, True, "[redacted 1]"])
@pytest.mark.parametrize("source", ["selected", "effective"])
def test_invalid_stream_policy_size_remains_unavailable_with_other_evidence(value: object, source: str) -> None:
    key = "stream-max-segment-size-bytes"
    auditor = _audit(
        "stream",
        regular={key: value if source == "selected" else 100},
        observed_fields={
            "policy": "regular",
            "effective_policy_definition": {key: value if source == "effective" else 100},
        },
    )
    comparison = auditor.compare(auditor, cluster_id="broker").stream_configuration_evidence
    assert comparison.indeterminate and not comparison.changed
    (row,) = comparison.unavailable
    assert row.setting == "stream_max_segment_size_bytes"
    expected = ConfigurationUncertainty.CAPTURED_NULL if value is None else ConfigurationUncertainty.INVALID_VALUE
    assert expected in row.after.uncertainties
    assert {item.value for item in row.after.evidence} == (
        {100, value} if value is None or type(value) is int else {100}
    )
    assert "redacted" not in repr(row)


@pytest.mark.parametrize("offset", [0, 42, 9007199254740993, 2**62 - 1])
def test_stream_initial_offset_keeps_exact_declaration_and_observation(offset: int) -> None:
    arguments = {"x-queue-type": "stream", "x-max-age": "2h", "x-stream-initial-offset": offset}
    auditor = _audit("stream", version="4.4.2", arguments=arguments, observed_fields={"arguments": arguments})

    (row,) = auditor.stream_retention()
    setting = row.stream_initial_offset
    assert setting is _one(auditor).configuration.stream_initial_offset
    assert setting.status == ConfigurationStatus.UNKNOWN
    assert setting.value is None
    assert setting.declared_argument.value == setting.observed_argument.value == offset
    assert setting.uncertainties == (ConfigurationUncertainty.STREAM_CREATION_CONFIGURATION_NOT_CAPTURED,)
    assert set(setting.evidence) == {
        ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-stream-initial-offset", offset),
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-stream-initial-offset", offset),
    }


@pytest.mark.parametrize(
    "declared,observed,extra_uncertainties",
    [
        ({}, {}, set()),
        ({}, None, {ConfigurationUncertainty.OBSERVATIONS_NOT_CAPTURED}),
        ({"x-stream-initial-offset": None}, {}, {ConfigurationUncertainty.CAPTURED_NULL}),
        ({}, {"x-stream-initial-offset": None}, {ConfigurationUncertainty.CAPTURED_NULL}),
        (
            {"x-stream-initial-offset": 0},
            {"x-stream-initial-offset": 42},
            {ConfigurationUncertainty.CONFLICTING_EVIDENCE},
        ),
        ({"x-stream-initial-offset": True}, {"x-stream-initial-offset": "1"}, {ConfigurationUncertainty.INVALID_VALUE}),
        (
            {"x-stream-initial-offset": -1},
            {"x-stream-initial-offset": 2**62},
            {ConfigurationUncertainty.INVALID_VALUE, ConfigurationUncertainty.CONFLICTING_EVIDENCE},
        ),
    ],
)
def test_stream_initial_offset_distinguishes_capture_inputs(
    declared: dict[str, object], observed: dict[str, object] | None, extra_uncertainties: set[ConfigurationUncertainty]
) -> None:
    auditor = _audit(
        "stream",
        version="4.4.2",
        arguments=declared,
        observed_fields={"arguments": {"x-queue-type": "stream", **observed}} if observed is not None else None,
    )
    (row,) = auditor.stream_retention()
    setting = row.stream_initial_offset
    assert setting.status == ConfigurationStatus.UNKNOWN
    assert setting.value is None
    assert (
        set(setting.uncertainties)
        == {ConfigurationUncertainty.STREAM_CREATION_CONFIGURATION_NOT_CAPTURED} | extra_uncertainties
    )
    key = "x-stream-initial-offset"
    assert {(item.source, item.key, item.value) for item in setting.evidence} == {
        (source, key, arguments[key])
        for source, arguments in (
            (ConfigurationSource.QUEUE_ARGUMENT, declared),
            (ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, observed or {}),
        )
        if key in arguments and (arguments[key] is None or type(arguments[key]) is int)
    }


@pytest.mark.parametrize("version", ["4.2.9", "4.3.9"])
def test_inapplicable_stream_initial_offset_distinguishes_observation_availability(version: str) -> None:
    unavailable = _audit("stream", version=version)
    omitted = _audit("stream", version=version, observed_fields={})
    captured_null = _audit(
        "stream",
        version=version,
        observed_fields={"arguments": {"x-queue-type": "stream", "x-stream-initial-offset": None}},
    )

    missing, absent, null = (
        ClusterAuditor.from_topology(auditor.topology).stream_retention()[0].stream_initial_offset
        for auditor in (unavailable, omitted, captured_null)
    )
    assert missing != absent
    assert all(setting.status == ConfigurationStatus.NOT_APPLICABLE for setting in (missing, absent, null))
    assert all(setting.value is None for setting in (missing, absent, null))
    assert missing.observed_argument.status == ConfigurationStatus.UNKNOWN
    assert missing.observed_argument.uncertainties == (ConfigurationUncertainty.OBSERVATIONS_NOT_CAPTURED,)
    assert absent.observed_argument.status == ConfigurationStatus.UNSET
    assert absent.observed_argument.evidence == ()
    assert null.observed_argument.status == ConfigurationStatus.UNKNOWN
    assert null.observed_argument.uncertainties == (ConfigurationUncertainty.CAPTURED_NULL,)
    assert null.observed_argument.evidence == (
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-stream-initial-offset", None),
    )


@pytest.mark.parametrize(
    "version,reason",
    [
        ("4.2.9", None),
        ("4.3.9", None),
        (None, ConfigurationUncertainty.BROKER_VERSION_NOT_CAPTURED),
        ("4.5.0", ConfigurationUncertainty.UNSUPPORTED_BROKER_VERSION),
        ("unknown", ConfigurationUncertainty.UNSUPPORTED_BROKER_VERSION),
    ],
)
def test_stream_initial_offset_keeps_observed_input_independently_of_version(
    version: str | None, reason: ConfigurationUncertainty | None
) -> None:
    auditor = _audit(
        "stream",
        version=version,
        omit_arguments=True,
        observed_fields={"arguments": {"x-queue-type": "stream", "x-stream-initial-offset": 42}},
    )

    (row,) = auditor.stream_retention()
    setting = row.stream_initial_offset
    assert setting.evidence == (
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-stream-initial-offset", 42),
    )
    assert setting.declared_argument.uncertainties == (ConfigurationUncertainty.ARGUMENTS_NOT_CAPTURED,)
    assert setting.observed_argument.value == 42
    assert setting.value is None
    if reason is None:
        assert setting.status == ConfigurationStatus.NOT_APPLICABLE
        assert setting.uncertainties == ()
    else:
        assert setting.status == ConfigurationStatus.UNKNOWN
        assert set(setting.uncertainties) == {
            ConfigurationUncertainty.ARGUMENTS_NOT_CAPTURED,
            ConfigurationUncertainty.STREAM_CREATION_CONFIGURATION_NOT_CAPTURED,
            reason,
        }


@pytest.mark.parametrize(
    "version, reason",
    [
        (None, ConfigurationUncertainty.BROKER_VERSION_NOT_CAPTURED),
        ("4.5.0", ConfigurationUncertainty.UNSUPPORTED_BROKER_VERSION),
    ],
)
def test_unknown_version_keeps_argument_evidence(version: str | None, reason: ConfigurationUncertainty) -> None:
    config = _one(_audit("classic", arguments={"x-max-length": 10}, version=version)).configuration
    assert config.max_length.uncertainties == (reason,)
    assert config.max_length.evidence[0].value == 10


def test_plugin_queue_has_unknown_semantics_and_retains_argument_evidence() -> None:
    vhost = _vhost("v", default_queue_type="x-plugin")
    auditor = ClusterAuditor(
        _response(rabbitmq_version="4.3.8", vhosts=[vhost], queues=[_queue("work", "v", **{"x-max-length": 10})])
    )
    result = _one(auditor)
    assert result.queue_type == "x-plugin"
    assert result.configuration.max_length.uncertainties == (ConfigurationUncertainty.UNSUPPORTED_QUEUE_TYPE,)
    assert result.configuration.max_length.evidence[0].value == 10
    assert result.configuration.stream_max_age_ms.status == ConfigurationStatus.UNKNOWN
    assert result.dead_letter_coverage.status == DeadLetterCoverageStatus.UNDETERMINED
