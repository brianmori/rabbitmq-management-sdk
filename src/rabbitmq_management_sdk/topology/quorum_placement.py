"""Resolve the current quorum member placement tag from offline configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from rabbitmq_management_sdk.topology.models import (
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
)
from rabbitmq_management_sdk.topology.queue_configuration import (
    _entry,
    _merge,
    _state,
    _unknown,
    captured_broker_version,
    captured_broker_versions,
    unknown_version,
)

if TYPE_CHECKING:
    from rabbitmq_management_sdk.topology.models import ConfigurationValue, QuorumPlacementDefault
    from rabbitmq_management_sdk.topology.queue_configuration import _Resolver

_PLACEMENT_DEFAULT_KEY = "quorum_queue_member_placement_tag"
_MINOR_44 = 4


def resolve_quorum_placement_tag(
    resolver: _Resolver, default: QuorumPlacementDefault | None
) -> ConfigurationValue[str]:
    """Apply RabbitMQ 4.4 policy, argument, and application setting precedence."""
    configured = resolver.setting("member-placement-tag", "right")
    version, minor = captured_broker_version(resolver.definitions)
    if default is None:
        fallback = _unknown(ConfigurationUncertainty.BROKER_DEFAULT_NOT_CAPTURED)
    elif default.tag_key is None:
        unset = ConfigurationEvidence(ConfigurationSource.BROKER_DEFAULT, _PLACEMENT_DEFAULT_KEY, None)
        fallback = _state(ConfigurationStatus.UNSET, (unset,))
    else:
        fallback = _entry(
            {_PLACEMENT_DEFAULT_KEY: default.tag_key}, _PLACEMENT_DEFAULT_KEY, ConfigurationSource.BROKER_DEFAULT
        )

    evidence = (*configured.evidence, *fallback.evidence)
    if minor in (2, 3):
        resolved = _state(ConfigurationStatus.NOT_APPLICABLE, evidence)
    elif minor == _MINOR_44:
        resolved = _merge(fallback, configured, "right")
    elif len(captured_broker_versions(resolver.definitions)) > 1:
        resolved = _unknown(ConfigurationUncertainty.CONFLICTING_EVIDENCE, evidence, configured.uncertainties)
    else:
        resolved = unknown_version(_merge(fallback, configured, "right"), version)
    return cast("ConfigurationValue[str]", resolved)
