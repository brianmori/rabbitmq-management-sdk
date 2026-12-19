"""Tests for queue request values shared with other resource domains."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from rabbitmq_management_sdk import (
    ClassicQueueRequest,
    DelayedRetryType,
    OverflowBehaviour,
    PolicyDefinition,
    QueueRequest,
    QuorumQueueOverflow,
    QuorumQueueRequest,
    StreamQueueRequest,
)

_MAX_DURATION_MS = 315_360_000_000


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["classic", "stream"])
def test_legacy_consumer_timeout_accepts_python_and_wire_names(kind: str) -> None:
    model = ClassicQueueRequest if kind == "classic" else StreamQueueRequest
    request = model(consumer_timeout=0)
    wire = {"x-queue-type": kind, "x-consumer-timeout": 0}

    assert QueueRequest.model_validate({"arguments": wire}).arguments == request
    assert request.model_dump(by_alias=True, exclude_none=True)["x-consumer-timeout"] == 0

    for invalid in (True, -1, 1.5, "1000"):
        with pytest.raises(ValidationError):
            model.model_validate({"x-consumer-timeout": invalid})


@pytest.mark.unit
@pytest.mark.parametrize("age", ["1Y", "1M", "7D", "01h", "30m", "1s"])
def test_stream_max_age_accepts_broker_units(age: str) -> None:
    assert StreamQueueRequest(max_age=age).model_dump(by_alias=True)["x-max-age"] == age
    assert PolicyDefinition(max_age=age).model_dump(by_alias=True)["max-age"] == age


@pytest.mark.unit
@pytest.mark.parametrize("age", ["7d", "0D", "7D\n", "\uff17D", "1D2h"])
def test_stream_max_age_rejects_invalid_durations(age: str) -> None:
    with pytest.raises(ValidationError):
        StreamQueueRequest.model_validate({"x-max-age": age})
    with pytest.raises(ValidationError):
        PolicyDefinition.model_validate({"max-age": age})


@pytest.mark.unit
@pytest.mark.parametrize("offset", [0, 42, 2**62 - 1])
def test_stream_initial_offset_accepts_python_and_wire_names(offset: int) -> None:
    request = QueueRequest(arguments=StreamQueueRequest(initial_offset=offset))
    wire = {"arguments": {"x-queue-type": "stream", "x-stream-initial-offset": offset}}

    assert QueueRequest.model_validate(wire) == request
    assert QueueRequest.model_validate({"arguments": {"queue_type": "stream", "initial_offset": offset}}) == request
    assert request.model_dump(by_alias=True, exclude_none=True)["arguments"] == wire["arguments"]


@pytest.mark.unit
@pytest.mark.parametrize("field", ["initial_offset", "x-stream-initial-offset"])
@pytest.mark.parametrize("value", [True, False, 0.0, 42.5, "42", -1, 2**62])
def test_stream_initial_offset_rejects_invalid_values(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        QueueRequest.model_validate({"arguments": {"x-queue-type": "stream", field: value}})


@pytest.mark.unit
def test_stream_initial_offset_is_a_stream_declaration_field() -> None:
    for model in (ClassicQueueRequest, QuorumQueueRequest, PolicyDefinition):
        assert "initial_offset" not in model.model_fields
    assert "x-stream-offset" not in StreamQueueRequest.model_validate({"x-stream-offset": 42}).model_dump(
        by_alias=True, exclude_none=True
    )


@pytest.mark.unit
def test_classic_queue_accepts_shared_reject_publish_dlx_behaviour() -> None:
    request = ClassicQueueRequest(overflow=OverflowBehaviour.REJECT_PUBLISH_DLX)

    assert request.model_dump(by_alias=True, exclude_none=True)["x-overflow"] == "reject-publish-dlx"


@pytest.mark.unit
def test_quorum_queue_keeps_its_narrower_overflow_domain() -> None:
    request = QuorumQueueRequest(overflow=QuorumQueueOverflow.REJECT_PUBLISH)
    assert request.overflow == "reject-publish"

    with pytest.raises(ValidationError):
        QuorumQueueRequest.model_validate({"x-overflow": "reject-publish-dlx"})


@pytest.mark.unit
def test_quorum_limits_accept_python_names_and_nested_wire_aliases() -> None:
    arguments = QuorumQueueRequest(max_length_bytes=8192, message_ttl=80_000, expires=600_000)
    wire = {
        "x-queue-type": "quorum",
        "x-max-length-bytes": 8192,
        "x-message-ttl": 80_000,
        "x-expires": 600_000,
    }

    assert QueueRequest.model_validate({"arguments": wire}) == QueueRequest(arguments=arguments)
    assert arguments.model_dump(by_alias=True, exclude_none=True, exclude_defaults=True) == {
        key: value for key, value in wire.items() if key != "x-queue-type"
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    ("byte_limit", "ttl", "expiry"),
    [(0, 0, 1), (2**40, _MAX_DURATION_MS, _MAX_DURATION_MS)],
    ids=["minimums", "large-byte-limit-and-max-durations"],
)
def test_quorum_limits_accept_boundary_values(byte_limit: int, ttl: int, expiry: int) -> None:
    fields = {"queue_type": "quorum", "max_length_bytes": byte_limit, "message_ttl": ttl, "expires": expiry}
    arguments = QueueRequest.model_validate({"arguments": fields}).arguments
    assert isinstance(arguments, QuorumQueueRequest)
    assert (arguments.max_length_bytes, arguments.message_ttl, arguments.expires) == (byte_limit, ttl, expiry)


@pytest.mark.unit
@pytest.mark.parametrize("field", ["x-max-length-bytes", "x-message-ttl", "x-expires"])
@pytest.mark.parametrize("value", [-1, True, False, 1.0, "1000"])
def test_nested_quorum_limits_require_nonnegative_integer_values(field: str, value: object) -> None:
    with pytest.raises(ValidationError) as raised:
        QueueRequest.model_validate({"arguments": {"x-queue-type": "quorum", field: value}})

    assert raised.value.errors()[0]["loc"] == ("arguments", "quorum", field)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field", "value"),
    [("x-message-ttl", _MAX_DURATION_MS + 1), ("x-expires", 0), ("x-expires", _MAX_DURATION_MS + 1)],
)
def test_nested_quorum_durations_enforce_broker_range(field: str, value: int) -> None:
    with pytest.raises(ValidationError) as raised:
        QueueRequest.model_validate({"arguments": {"x-queue-type": "quorum", field: value}})

    assert raised.value.errors()[0]["loc"] == ("arguments", "quorum", field)


@pytest.mark.unit
@pytest.mark.parametrize("retry_type", list(DelayedRetryType))
def test_quorum_configuration_accepts_python_names_and_wire_aliases(retry_type: DelayedRetryType) -> None:
    request = QuorumQueueRequest(
        delayed_retry_type=retry_type,
        delayed_retry_min=1000,
        delayed_retry_max=30_000,
        consumer_timeout=0,
        consumer_disconnected_timeout=60_000,
    )
    wire = request.model_dump(by_alias=True, exclude_none=True)
    assert wire == {
        "x-queue-type": "quorum",
        "x-delivery-limit": 20,
        "x-overflow": "drop-head",
        "x-delayed-retry-type": retry_type.value,
        "x-delayed-retry-min": 1000,
        "x-delayed-retry-max": 30_000,
        "x-consumer-timeout": 0,
        "x-consumer-disconnected-timeout": 60_000,
    }
    assert QuorumQueueRequest.model_validate(wire) == request


@pytest.mark.unit
@pytest.mark.parametrize("field", ["delayed_retry_min", "delayed_retry_max"])
@pytest.mark.parametrize("value", [0, -1, 1.5, True, "1000", "1s"])
def test_quorum_retry_delays_require_positive_integer_milliseconds(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        QuorumQueueRequest.model_validate({field: value})


@pytest.mark.unit
@pytest.mark.parametrize("field", ["consumer_timeout", "consumer_disconnected_timeout"])
@pytest.mark.parametrize("value", [-1, 1.5, True, "1000", "1s"])
def test_quorum_timeouts_require_nonnegative_integer_milliseconds(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        QuorumQueueRequest.model_validate({field: value})


@pytest.mark.unit
def test_queue_arguments_do_not_enforce_policy_cross_field_constraints() -> None:
    # Broker resolves queue arguments and policy together, independently per key.
    assert QuorumQueueRequest(delayed_retry_type=DelayedRetryType.ALL).delayed_retry_min is None
    request = QuorumQueueRequest(delayed_retry_min=1000, delayed_retry_max=1)
    assert request.delayed_retry_max == 1
    assert QuorumQueueRequest(consumer_disconnected_timeout=0).consumer_disconnected_timeout == 0
    with pytest.raises(ValidationError):
        QuorumQueueRequest.model_validate({"x-delayed-retry-type": "exponential"})


@pytest.mark.unit
def test_quorum_member_placement_tag_preserves_exact_spelling() -> None:
    tag = " AZ-é "
    arguments = QuorumQueueRequest(member_placement_tag=tag)
    wire = {"x-queue-type": "quorum", "x-member-placement-tag": tag}
    assert QueueRequest.model_validate({"arguments": wire}).arguments == arguments
    assert arguments.member_placement_tag == tag
    assert arguments.model_dump(by_alias=True, exclude_none=True)["x-member-placement-tag"] == tag
    for model in (ClassicQueueRequest, StreamQueueRequest):
        assert "member_placement_tag" not in model.model_fields
        assert "x-member-placement-tag" not in model.model_validate(
            wire | {"x-queue-type": model().queue_type}
        ).model_dump(by_alias=True, exclude_none=True)


@pytest.mark.unit
@pytest.mark.parametrize("field", ["member_placement_tag", "x-member-placement-tag"])
@pytest.mark.parametrize("value", ["", 0, False, 1.5, b"az", {"key": "az"}])
def test_quorum_member_placement_tag_requires_nonempty_string(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        QuorumQueueRequest.model_validate({field: value})
