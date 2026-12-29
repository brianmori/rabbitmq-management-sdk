"""Compare captured stream inputs independently of the applied configuration."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from rabbitmq_management_sdk.topology.comparison import (
    StreamConfigurationEvidenceChange,
    StreamConfigurationEvidenceComparison,
)
from rabbitmq_management_sdk.topology.models import (
    ConfigurationStatus,
    ConfigurationUncertainty,
    ConfigurationValue,
    StreamSegmentSize,
)
from rabbitmq_management_sdk.topology.queue_limits import _retained_queue_limits

if TYPE_CHECKING:
    from collections.abc import Iterable

    from rabbitmq_management_sdk.topology.comparison import ComparisonEvidence
    from rabbitmq_management_sdk.topology.models import NodeId, QueueNode, StreamInitialOffset


def _segment_size(value: ConfigurationValue[int]) -> StreamSegmentSize:
    if isinstance(value, StreamSegmentSize):
        return value
    # Hand-built graphs can supply just the original aggregate ConfigurationValue.
    return StreamSegmentSize(value.value, value.status, value.evidence, value.uncertainties)


def _numeric_evidence[T: ConfigurationValue[int]](value: T) -> T:
    """Exclude opaque and malformed text from creation-setting evidence."""
    evidence = tuple(item for item in value.evidence if not isinstance(item.value, str))
    return value if evidence == value.evidence else replace(value, evidence=evidence)


def _inputs[T: (StreamInitialOffset, StreamSegmentSize)](setting: T) -> T:
    declared = _numeric_evidence(setting.declared_argument)
    observed = _numeric_evidence(setting.observed_argument)
    if declared is not setting.declared_argument or observed is not setting.observed_argument:
        setting = replace(setting, declared_argument=declared, observed_argument=observed)
    return _numeric_evidence(setting)


def _unavailable(setting: StreamInitialOffset | StreamSegmentSize) -> bool:
    # Missing creation history limits what was applied, not what the captures reported.
    if ConfigurationStatus.UNKNOWN in (setting.declared_argument.status, setting.observed_argument.status):
        return True
    return any(
        reason
        not in {
            ConfigurationUncertainty.STREAM_CREATION_CONFIGURATION_NOT_CAPTURED,
            ConfigurationUncertainty.CONFLICTING_EVIDENCE,
        }
        for reason in setting.uncertainties
    )


def compare_stream_evidence(
    shared: Iterable[tuple[NodeId, QueueNode, QueueNode]], evidence: ComparisonEvidence
) -> StreamConfigurationEvidenceComparison:
    """Compare the two creation settings for each shared stream in canonical order."""
    changed, conflicts, unavailable = [], [], []
    for identity, before, after in shared:
        if before.queue_type != "stream" or after.queue_type != "stream":
            continue
        left, right = _retained_queue_limits(before), _retained_queue_limits(after)
        for row in (
            StreamConfigurationEvidenceChange(
                identity,
                "stream_initial_offset",
                _inputs(left.stream_initial_offset),
                _inputs(right.stream_initial_offset),
            ),
            StreamConfigurationEvidenceChange(
                identity,
                "stream_max_segment_size_bytes",
                _inputs(_segment_size(left.stream_max_segment_size_bytes)),
                _inputs(_segment_size(right.stream_max_segment_size_bytes)),
            ),
        ):
            if row.before != row.after:
                changed.append(row)
            if any(
                value.arguments_conflict or ConfigurationUncertainty.CONFLICTING_EVIDENCE in value.uncertainties
                for value in (row.before, row.after)
            ):
                conflicts.append(row)
            if _unavailable(row.before) or _unavailable(row.after):
                unavailable.append(row)
    return StreamConfigurationEvidenceComparison(tuple(changed), tuple(conflicts), tuple(unavailable), evidence)
