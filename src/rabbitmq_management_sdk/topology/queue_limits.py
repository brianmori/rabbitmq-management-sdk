"""Resolve queue limits and stream retention from captured configuration."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, cast

from rabbitmq_management_sdk.resources.v4.common import _MAX_STREAM_INITIAL_OFFSET
from rabbitmq_management_sdk.topology.models import (
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    ConfigurationValue,
    QueueLimitsConfiguration,
    StreamInitialOffset,
    StreamSegmentSize,
    _stream_arguments_conflict,
)
from rabbitmq_management_sdk.topology.ordering import node_sort_key
from rabbitmq_management_sdk.topology.queue_configuration import (
    _default,
    _derived,
    _entry,
    _state,
    _unknown,
    captured_broker_version,
    captured_broker_versions,
    unknown_version,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Never

    from rabbitmq_management_sdk.topology.dead_letter import DeadLetterCoverage
    from rabbitmq_management_sdk.topology.models import ClusterTopology, NodeId, QueueNode, QuorumDeliveryConfiguration
    from rabbitmq_management_sdk.topology.queue_configuration import _Resolver, _Value

_AGE_UNIT_MS = {
    "Y": 365 * 86_400_000,
    "M": 30 * 86_400_000,
    "D": 86_400_000,
    "h": 3_600_000,
    "m": 60_000,
    "s": 1_000,
}
_NOT_APPLICABLE: ConfigurationValue[Never] = ConfigurationValue(
    status=ConfigurationStatus.NOT_APPLICABLE, uncertainties=()
)
_OFFSET_NOT_APPLICABLE = StreamInitialOffset(status=ConfigurationStatus.NOT_APPLICABLE, uncertainties=())
_STANDARD_TYPES = frozenset({"classic", "quorum", "stream"})
_STREAM_INITIAL_OFFSET_KEY = "x-stream-initial-offset"
_SEGMENT_SIZE_KEY = "stream-max-segment-size-bytes"


def _stream_age_ms(setting: _Value) -> ConfigurationValue[int]:
    if setting.value is None:
        return cast("ConfigurationValue[int]", setting)
    match = re.fullmatch(r"([0-9]+)([YMDhms])", setting.value) if isinstance(setting.value, str) else None
    try:
        amount = int(match[1]) if match else 0
    except ValueError:
        amount = 0
    if match is None or amount == 0:
        return cast("ConfigurationValue[int]", _unknown(ConfigurationUncertainty.INVALID_VALUE, setting.evidence))
    age = amount * _AGE_UNIT_MS[match[2]]
    return cast("ConfigurationValue[int]", _derived(age, "stream_max_age_ms", setting))


def _stream_argument(arguments: Mapping[str, object], source: ConfigurationSource, key: str) -> ConfigurationValue[int]:
    """Keep exact integers and nulls from a single captured argument map."""
    value = arguments.get(key)
    if value is not None and type(value) is not int:
        return ConfigurationValue(uncertainties=(ConfigurationUncertainty.INVALID_VALUE,))
    setting = _entry(arguments, key, source, minimum=0)
    if key == _STREAM_INITIAL_OFFSET_KEY and type(value) is int and value > _MAX_STREAM_INITIAL_OFFSET:
        return ConfigurationValue(evidence=setting.evidence, uncertainties=(ConfigurationUncertainty.INVALID_VALUE,))
    return cast("ConfigurationValue[int]", setting)


def _stream_arguments(resolver: _Resolver, key: str) -> tuple[ConfigurationValue[int], ConfigurationValue[int]]:
    declared = (
        _stream_argument(resolver.queue.arguments.root, ConfigurationSource.QUEUE_ARGUMENT, key)
        if "arguments" in resolver.queue.model_fields_set
        else ConfigurationValue(uncertainties=(ConfigurationUncertainty.ARGUMENTS_NOT_CAPTURED,))
    )
    observed_arguments = resolver._observed_arguments
    observed = (
        _stream_argument(observed_arguments, ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, key)
        if observed_arguments is not None
        else ConfigurationValue(uncertainties=(ConfigurationUncertainty.OBSERVATIONS_NOT_CAPTURED,))
    )
    return declared, observed


def _stream_segment_size(resolver: _Resolver) -> StreamSegmentSize:
    declared, observed = _stream_arguments(resolver, f"x-{_SEGMENT_SIZE_KEY}")
    policy = resolver._policy(_SEGMENT_SIZE_KEY, minimum=0)
    # Preserve the normal argument precedence while retaining both inputs for comparison.
    argument = declared
    if "arguments" not in resolver.queue.model_fields_set and resolver._observed_arguments is not None:
        argument = observed
    uncertainties = (
        ConfigurationUncertainty.STREAM_CREATION_CONFIGURATION_NOT_CAPTURED,
        *argument.uncertainties,
        *policy.uncertainties,
    )
    if _stream_arguments_conflict(declared, observed):
        uncertainties += (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
    policy_evidence = tuple(item for item in policy.evidence if not isinstance(item.value, str))
    return StreamSegmentSize(
        evidence=(*declared.evidence, *observed.evidence, *policy_evidence),
        uncertainties=uncertainties,
        declared_argument=declared,
        observed_argument=observed,
    )


def _stream_initial_offset(resolver: _Resolver, version: str | None, minor: int | None) -> StreamInitialOffset:
    declared, observed = _stream_arguments(resolver, _STREAM_INITIAL_OFFSET_KEY)
    evidence = (*declared.evidence, *observed.evidence)
    if minor in (2, 3):
        setting = _state(ConfigurationStatus.NOT_APPLICABLE, evidence)
    else:
        uncertainties = (*declared.uncertainties, *observed.uncertainties)
        if _stream_arguments_conflict(declared, observed):
            uncertainties += (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
        setting = _unknown(ConfigurationUncertainty.STREAM_CREATION_CONFIGURATION_NOT_CAPTURED, evidence, uncertainties)
        if minor is None:
            setting = (
                _unknown(ConfigurationUncertainty.CONFLICTING_EVIDENCE, evidence, setting.uncertainties)
                if len(captured_broker_versions(resolver.definitions)) > 1
                else unknown_version(setting, version)
            )
    return StreamInitialOffset(
        status=setting.status,
        evidence=setting.evidence,
        uncertainties=setting.uncertainties,
        declared_argument=declared,
        observed_argument=observed,
    )


def resolve_queue_limits(
    resolver: _Resolver, quorum_delivery: QuorumDeliveryConfiguration | None
) -> QueueLimitsConfiguration:
    """Resolve versioned per-type settings while constructing a queue node."""
    version, minor = captured_broker_version(resolver.definitions)
    overflow: ConfigurationValue[str]
    stream_age: ConfigurationValue[int]
    stream_segment_size: ConfigurationValue[int]
    stream_initial_offset: StreamInitialOffset

    def unsupported_type(key: str) -> _Value:
        argument = _entry(resolver.queue.arguments.root, f"x-{key}", ConfigurationSource.QUEUE_ARGUMENT)
        return _unknown(ConfigurationUncertainty.UNSUPPORTED_QUEUE_TYPE, argument.evidence, argument.uncertainties)

    def number(key: str, *, minimum: int = 0, stream: bool = False) -> ConfigurationValue[int]:
        if resolver.queue_type not in _STANDARD_TYPES:
            return cast("ConfigurationValue[int]", unsupported_type(key))
        if stream != (resolver.queue_type == "stream"):
            return _NOT_APPLICABLE
        setting = resolver.setting(key, "right" if stream else "min", minimum=minimum)
        return cast("ConfigurationValue[int]", setting if minor is not None else unknown_version(setting, version))

    if resolver.queue_type == "stream":
        age = resolver.setting("max-age", "right")
        stream_age = _stream_age_ms(age if minor is not None else unknown_version(age, version))
        stream_segment_size = _stream_segment_size(resolver)
        stream_initial_offset = _stream_initial_offset(resolver, version, minor)
        overflow = _NOT_APPLICABLE
    elif resolver.queue_type in _STANDARD_TYPES:
        stream_age = stream_segment_size = _NOT_APPLICABLE
        stream_initial_offset = _OFFSET_NOT_APPLICABLE
        if quorum_delivery is not None:
            overflow = quorum_delivery.overflow
        else:
            setting = resolver.setting("overflow", "left")
            overflow = cast(
                "ConfigurationValue[str]",
                _default(setting, "overflow", "drop-head") if minor is not None else unknown_version(setting, version),
            )
    else:
        stream_age = cast("ConfigurationValue[int]", unsupported_type("max-age"))
        stream_segment_size = cast("ConfigurationValue[int]", unsupported_type(_SEGMENT_SIZE_KEY))
        stream_initial_offset = StreamInitialOffset(uncertainties=(ConfigurationUncertainty.UNSUPPORTED_QUEUE_TYPE,))
        overflow = cast("ConfigurationValue[str]", unsupported_type("overflow"))

    return QueueLimitsConfiguration(
        broker_version=version,
        max_length=number("max-length"),
        max_length_bytes=number("max-length-bytes"),
        overflow=overflow,
        message_ttl_ms=number("message-ttl"),
        queue_expiry_ms=number("expires", minimum=1),
        stream_max_age_ms=stream_age,
        stream_max_length_bytes=number("max-length-bytes", stream=True),
        stream_max_segment_size_bytes=stream_segment_size,
        stream_initial_offset=stream_initial_offset,
    )


@dataclass(frozen=True, slots=True)
class QueueLimits:
    """Limits and existing dead-letter coverage for one declared queue."""

    configuration: QueueLimitsConfiguration
    dead_letter_coverage: DeadLetterCoverage

    @property
    def queue(self) -> NodeId:
        """Return the full identity of the declared queue."""
        return self.dead_letter_coverage.queue.id

    @property
    def queue_type(self) -> str:
        """Return the queue type represented by the captured node."""
        return self.dead_letter_coverage.queue.queue_type


class StreamRetentionStatus(StrEnum):
    """Whether a stream has age or byte retention in the captured configuration."""

    CONFIGURED = "configured"
    MISSING = "missing"
    INDETERMINATE = "indeterminate"


@dataclass(frozen=True, slots=True)
class StreamRetention:
    """Retention settings and creation-time argument evidence for one stream.

    Age and byte settings determine ``status``. Segment size and initial log
    offset retain captured inputs when the applied settings are unknown.
    """

    queue: NodeId
    stream_max_age_ms: ConfigurationValue[int]
    stream_max_length_bytes: ConfigurationValue[int]
    stream_max_segment_size_bytes: ConfigurationValue[int]
    stream_initial_offset: StreamInitialOffset = field(default_factory=StreamInitialOffset)

    @property
    def status(self) -> StreamRetentionStatus:
        """Classify the stream using the resolved age and byte limits."""
        age_status = self.stream_max_age_ms.status
        byte_status = self.stream_max_length_bytes.status
        if ConfigurationStatus.KNOWN in (age_status, byte_status):
            return StreamRetentionStatus.CONFIGURED
        if age_status == byte_status == ConfigurationStatus.UNSET:
            return StreamRetentionStatus.MISSING
        return StreamRetentionStatus.INDETERMINATE


def stream_retention(topology: ClusterTopology) -> tuple[StreamRetention, ...]:
    """Report retained configuration for declared streams in canonical order."""
    streams = sorted(
        (queue for queue in topology.queues if queue.queue_type == "stream"), key=lambda queue: node_sort_key(queue.id)
    )
    results = []
    for queue in streams:
        limits = queue.queue_limits or QueueLimitsConfiguration()
        results.append(
            StreamRetention(
                queue=queue.id,
                stream_max_age_ms=limits.stream_max_age_ms,
                stream_max_length_bytes=limits.stream_max_length_bytes,
                stream_max_segment_size_bytes=limits.stream_max_segment_size_bytes,
                stream_initial_offset=limits.stream_initial_offset,
            )
        )
    return tuple(results)


def _retained_queue_limits(queue: QueueNode) -> QueueLimitsConfiguration:
    """Read resolved limits or supply applicability for a hand-built node."""
    if queue.queue_limits is not None:
        return queue.queue_limits
    if queue.queue_type == "stream":
        return QueueLimitsConfiguration(
            max_length=_NOT_APPLICABLE,
            max_length_bytes=_NOT_APPLICABLE,
            overflow=_NOT_APPLICABLE,
            message_ttl_ms=_NOT_APPLICABLE,
            queue_expiry_ms=_NOT_APPLICABLE,
        )
    if queue.queue_type in {"classic", "quorum"}:
        delivery = queue.quorum_delivery
        return QueueLimitsConfiguration(
            broker_version=delivery.broker_version if delivery is not None else None,
            overflow=delivery.overflow if delivery is not None else ConfigurationValue(),
            stream_max_age_ms=_NOT_APPLICABLE,
            stream_max_length_bytes=_NOT_APPLICABLE,
            stream_max_segment_size_bytes=_NOT_APPLICABLE,
            stream_initial_offset=_OFFSET_NOT_APPLICABLE,
        )
    unknown: ConfigurationValue[Never] = ConfigurationValue(
        uncertainties=(ConfigurationUncertainty.UNSUPPORTED_QUEUE_TYPE,)
    )
    return QueueLimitsConfiguration(
        max_length=unknown,
        max_length_bytes=unknown,
        overflow=unknown,
        message_ttl_ms=unknown,
        queue_expiry_ms=unknown,
        stream_max_age_ms=unknown,
        stream_max_length_bytes=unknown,
        stream_max_segment_size_bytes=unknown,
        stream_initial_offset=StreamInitialOffset(uncertainties=unknown.uncertainties),
    )


def queue_limits(coverage: tuple[DeadLetterCoverage, ...]) -> tuple[QueueLimits, ...]:
    """Pair retained limits with the same canonically ordered DLX results."""
    return tuple(QueueLimits(_retained_queue_limits(dlx.queue), dlx) for dlx in coverage)
