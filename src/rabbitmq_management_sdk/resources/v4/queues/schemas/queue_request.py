from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, model_validator

from rabbitmq_management_sdk.resources.base import RabbitMQRequest
from rabbitmq_management_sdk.resources.v4.common import (
    DeadLetterStrategy,
    DelayedRetryType,
    OverflowBehaviour,
    StreamMaxAge,
)

# ---------------------------------------------------------------------------
# Arguments — per queue type (request side)
# ---------------------------------------------------------------------------

# RabbitMQ applies this ten-year ceiling to declaration TTL and expiry.
_MAX_QUEUE_EXPIRY_MS = 315_360_000_000
_MAX_STREAM_INITIAL_OFFSET = 2**62 - 1


class QuorumQueueOverflow(StrEnum):
    """Overflow behaviours supported by quorum queue declarations."""

    DROP_HEAD = "drop-head"
    REJECT_PUBLISH = "reject-publish"


class ClassicQueueRequest(RabbitMQRequest):
    """Arguments for declaring a classic queue.

    Attributes:
        queue_type: Fixed at "classic".
        message_ttl: Message expiration in milliseconds.
        max_length: Limit on the number of messages; triggers overflow policy.
        max_length_bytes: Limit on total queue size in bytes.
        overflow: Strategy ("drop-head", "reject-publish") when limits hit.
        dead_letter_exchange: Target exchange for expired/rejected messages.
        dead_letter_routing_key: Routing key for the dead letter exchange.
        single_active_consumer: If True, only one consumer receives messages.
        expires: TTL (ms) for the queue itself when unused.
        consumer_timeout: Legacy channel acknowledgement timeout in milliseconds (4.2).
    """

    queue_type: Literal["classic"] = Field("classic", alias="x-queue-type", frozen=True)
    message_ttl: int | None = Field(None, alias="x-message-ttl")
    max_length: int | None = Field(None, alias="x-max-length")
    max_length_bytes: int | None = Field(None, alias="x-max-length-bytes")
    overflow: OverflowBehaviour | None = Field(OverflowBehaviour.DROP_HEAD, alias="x-overflow")
    dead_letter_exchange: str | None = Field(None, alias="x-dead-letter-exchange")
    dead_letter_routing_key: str | None = Field(None, alias="x-dead-letter-routing-key")
    single_active_consumer: bool | None = Field(None, alias="x-single-active-consumer")
    expires: int | None = Field(None, alias="x-expires")
    consumer_timeout: int | None = Field(None, alias="x-consumer-timeout", ge=0, strict=True)


class QuorumQueueRequest(RabbitMQRequest):
    """Arguments for declaring a high-availability quorum queue.

    Attributes:
        queue_type: Fixed at "quorum" for replicated consistency.
        delivery_limit: Max delivery attempts before dropping or dead-lettering.
        dead_letter_exchange: Exchange to route failed or expired messages.
        dead_letter_routing_key: Routing key used for the dead-letter exchange.
        dead_letter_strategy: Routing strategy ("at-most-once", "at-least-once").
        overflow: Strategy ("drop-head", "reject-publish") when limits hit.
        single_active_consumer: If True, restricts consumption to one node at a time.
        max_length: Limit on total message count before overflow logic triggers.
        max_length_bytes: Limit on total message body bytes.
        message_ttl: Message expiration in milliseconds.
        expires: Expiry in milliseconds for the unused queue.
        initial_cluster_size: Number of nodes the queue should be hosted on.
        member_placement_tag: Node tag key used for quorum member placement (4.4+).
        delayed_retry_type: RabbitMQ 4.3 retry selector; omitted by default.
        delayed_retry_min: Positive retry delay in milliseconds (4.3+).
        delayed_retry_max: Positive retry delay cap in milliseconds (4.3+).
        consumer_timeout: Acknowledgement timeout in milliseconds, channel-level on 4.2 and queue-owned on 4.3.
        consumer_disconnected_timeout: Nonnegative disconnected-node timeout in
            milliseconds (4.3+).
    """

    queue_type: Literal["quorum"] = Field("quorum", alias="x-queue-type", frozen=True)
    delivery_limit: int | None = Field(20, alias="x-delivery-limit")
    dead_letter_exchange: str | None = Field(None, alias="x-dead-letter-exchange")
    dead_letter_routing_key: str | None = Field(None, alias="x-dead-letter-routing-key")
    dead_letter_strategy: DeadLetterStrategy | None = Field(None, alias="x-dead-letter-strategy")
    overflow: QuorumQueueOverflow | None = Field(QuorumQueueOverflow.DROP_HEAD, alias="x-overflow")
    single_active_consumer: bool | None = Field(None, alias="x-single-active-consumer")
    max_length: int | None = Field(None, alias="x-max-length")
    max_length_bytes: int | None = Field(None, alias="x-max-length-bytes", ge=0, strict=True)
    message_ttl: int | None = Field(None, alias="x-message-ttl", ge=0, le=_MAX_QUEUE_EXPIRY_MS, strict=True)
    expires: int | None = Field(None, alias="x-expires", gt=0, le=_MAX_QUEUE_EXPIRY_MS, strict=True)
    initial_cluster_size: int | None = Field(None, alias="x-quorum-initial-group-size")
    member_placement_tag: str | None = Field(None, alias="x-member-placement-tag", min_length=1, strict=True)
    delayed_retry_type: DelayedRetryType | None = Field(None, alias="x-delayed-retry-type")
    delayed_retry_min: int | None = Field(None, alias="x-delayed-retry-min", gt=0, strict=True)
    delayed_retry_max: int | None = Field(None, alias="x-delayed-retry-max", gt=0, strict=True)
    consumer_timeout: int | None = Field(None, alias="x-consumer-timeout", ge=0, strict=True)
    consumer_disconnected_timeout: int | None = Field(None, alias="x-consumer-disconnected-timeout", ge=0, strict=True)

    @model_validator(mode="after")
    def quorum_queue_validate(self) -> QuorumQueueRequest:
        """Ensures that 'at-least-once' dead lettering is only used
        with 'reject-publish' overflow.

        Raises:
            ValueError: If 'at-least-once' dead lettering is used with non-'reject-publish' overflow.
        """
        if (
            self.dead_letter_strategy == DeadLetterStrategy.AT_LEAST_ONCE
            and self.overflow != QuorumQueueOverflow.REJECT_PUBLISH
        ):
            raise ValueError(
                f"dead_letter_strategy '{DeadLetterStrategy.AT_LEAST_ONCE}' "
                f"requires overflow to be set to '{QuorumQueueOverflow.REJECT_PUBLISH}'."
            )

        if self.dead_letter_strategy is not None and self.dead_letter_exchange is None:
            raise ValueError(
                "dead_letter_strategy requires dead_letter_exchange to be configured. "
                "The broker will warn and ignore dead_letter_strategy without a DLX."
            )
        return self


class StreamQueueRequest(RabbitMQRequest):
    """Arguments for declaring a high-throughput Stream queue.

    Attributes:
        queue_type: Fixed at "stream" for append-only log storage.
        max_length_bytes: Maximum total size of the stream on disk.
        max_age: Maximum age of data (e.g., "7D", "24h", "30m").
            Older data is truncated.
        stream_max_segment_size: Size in bytes for individual segment files on disk.
        initial_cluster_size: Number of cluster nodes used for replication (must be odd).
        initial_offset: Starting log offset when creating the stream on RabbitMQ 4.4 or later.
        consumer_timeout: Legacy channel acknowledgement timeout in milliseconds (4.2).
    """

    queue_type: Literal["stream"] = Field("stream", alias="x-queue-type", frozen=True)
    max_length_bytes: int | None = Field(None, alias="x-max-length-bytes")
    max_age: StreamMaxAge | None = Field(None, alias="x-max-age")
    stream_max_segment_size: int | None = Field(None, alias="x-stream-max-segment-size-bytes")
    initial_cluster_size: int | None = Field(None, alias="x-initial-cluster-size")
    initial_offset: int | None = Field(
        None, alias="x-stream-initial-offset", ge=0, le=_MAX_STREAM_INITIAL_OFFSET, strict=True
    )
    consumer_timeout: int | None = Field(None, alias="x-consumer-timeout", ge=0, strict=True)


type QueueRequestArguments = Annotated[
    ClassicQueueRequest | QuorumQueueRequest | StreamQueueRequest,
    Field(discriminator="queue_type"),
]


class QueueDeleteOptions(RabbitMQRequest):
    if_empty: bool = Field(False, alias="if-empty")
    if_unused: bool = Field(False, alias="if-unused")

    def to_query_params(self) -> dict[str, str]:
        params = {}
        if self.if_empty:
            params["if-empty"] = "true"
        if self.if_unused:
            params["if-unused"] = "true"
        return params


# ---------------------------------------------------------------------------
# Queue request payload
# ---------------------------------------------------------------------------


class QueueRequest(RabbitMQRequest):
    """Full payload for ``HTTP_METHOD /api/queues/{vhost}/{name}``.

    Example — classic queue with TTL::

        QueueRequest(
            arguments=ClassicQueueRequest(message_ttl=60000),
        )

    Example — quorum queue::

        QueueRequest(
            arguments=QuorumQueueRequest(delivery_limit=5, max_length_bytes=8192, message_ttl=80_000, expires=600_000),
        )
    """

    durable: bool = True
    auto_delete: bool = False
    arguments: QueueRequestArguments
