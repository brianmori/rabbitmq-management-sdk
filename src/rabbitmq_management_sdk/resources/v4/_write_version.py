"""Version requirements for v4 management operations and settings."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rabbitmq_management_sdk.exceptions import UnsupportedBrokerFeatureError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rabbitmq_management_sdk.client.config import RabbitMQVersion

type _Version = tuple[int, int, int]

_RABBITMQ_43 = (4, 3, 0)
QUORUM_POLICY_WRITE_VERSIONS = {
    "delayed-retry-type": _RABBITMQ_43,
    "delayed-retry-min": _RABBITMQ_43,
    "delayed-retry-max": _RABBITMQ_43,
    "consumer-disconnected-timeout": _RABBITMQ_43,
    "member-placement-tag": (4, 4, 0),
}
QUEUE_WRITE_VERSIONS = {
    **{f"x-{key}": minimum for key, minimum in QUORUM_POLICY_WRITE_VERSIONS.items()},
    "x-stream-initial-offset": (4, 4, 0),
}
SHOVEL_WRITE_VERSIONS = {"src-consumer-name": _RABBITMQ_43}


def require_broker_feature(
    feature: str,
    broker_version: RabbitMQVersion | None,
    *,
    minimum: _Version | None = None,
    removed_in: _Version | None = None,
) -> None:
    """Check the known broker version before requesting a versioned feature."""
    if broker_version is None:
        return
    detected = (broker_version.major, broker_version.minor, broker_version.patch)
    if minimum is not None and detected < minimum:
        raise UnsupportedBrokerFeatureError(
            feature=feature,
            broker_version=str(broker_version),
            minimum_version=".".join(map(str, minimum)),
        )
    if removed_in is not None and detected >= removed_in:
        raise UnsupportedBrokerFeatureError(
            feature=feature,
            broker_version=str(broker_version),
            removed_in=".".join(map(str, removed_in)),
        )


def validate_write_version(
    payload: Mapping[str, object],
    broker_version: RabbitMQVersion | None,
    minimum_versions: Mapping[str, _Version],
) -> None:
    """Reject version-gated settings in the serialized request before sending it."""
    if broker_version is None:
        return

    for feature, minimum in minimum_versions.items():
        if feature in payload:
            require_broker_feature(feature, broker_version, minimum=minimum)
