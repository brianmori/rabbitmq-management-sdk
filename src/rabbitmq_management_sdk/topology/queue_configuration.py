"""Resolve captured queue settings from declarations and broker-selected policies."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from functools import cached_property
from typing import TYPE_CHECKING, Literal, cast

from rabbitmq_management_sdk._capture_text import _is_opaque_capture_text, _is_redaction_placeholder
from rabbitmq_management_sdk.exceptions import TopologyParseError
from rabbitmq_management_sdk.resources.v4.common import DeadLetterStrategy, OverflowBehaviour
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QuorumQueueResponse
from rabbitmq_management_sdk.topology._policy_eligibility import _queue_policy_eligible
from rabbitmq_management_sdk.topology.models import (
    _PLACEMENT_TAG_KEYS,
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    ConfigurationValue,
    NodeId,
    NodeKind,
)
from rabbitmq_management_sdk.topology.policy_routes import (
    _apply_to_matches,
    _observed_user_policy,
    _policy_selection_captured,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
        ClusterDefinitionsResponse,
        ClusterExportQueue,
    )
    from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse
    from rabbitmq_management_sdk.topology._operator_policies import _NamedPolicySettings, _OperatorPolicyIndex

type _Value = ConfigurationValue[str | int]
type _ResolvedSetting = ConfigurationValue[int] | ConfigurationValue[str]
type _Merge = Literal["left", "right", "min", "max", "limit"]

_POLICY_MERGES: dict[str, _Merge] = {
    "delayed-retry-type": "right",
    "delayed-retry-min": "max",
    "delayed-retry-max": "min",
    "delivery-limit": "limit",
    "overflow": "right",
    "max-length": "min",
    "max-length-bytes": "min",
    "message-ttl": "min",
    "expires": "min",
    "member-placement-tag": "right",
}
_MAX_DECLARED_EXPIRY_MS = 315_360_000_000
_SEGMENT_SIZE_KEY = "stream-max-segment-size-bytes"
_OBSERVED_ARGUMENT_KEYS = {
    "classic": frozenset({"x-dead-letter-exchange", "x-max-length-bytes", "x-message-ttl"}),
    "quorum": frozenset(field.alias for field in QuorumQueueResponse.model_fields.values()),
    "stream": frozenset({"x-max-age", "x-max-length-bytes", "x-stream-max-segment-size-bytes"}),
}
_OBSERVED_QUORUM_ARGUMENT_CHOICES = {
    "x-dead-letter-strategy": frozenset(DeadLetterStrategy),
    "x-overflow": frozenset(OverflowBehaviour),
}


def captured_broker_versions(definitions: ClusterDefinitionsResponse) -> tuple[str, ...]:
    """Retain broker version claims and recognize legacy RabbitMQ product metadata."""
    versions = tuple(
        dict.fromkeys(version for version in (definitions.rabbitmq_version, definitions.rabbit_version) if version)
    )
    if not versions and definitions.product_name in (None, "RabbitMQ") and definitions.product_version:
        return (definitions.product_version,)
    return versions


def captured_broker_version(definitions: ClusterDefinitionsResponse) -> tuple[str | None, int | None]:
    """Return the unambiguous captured version and a supported 4.2, 4.3, or 4.4 minor number."""
    versions = captured_broker_versions(definitions)
    version = versions[0] if len(versions) == 1 else None
    match = re.fullmatch(r"4\.([234])\.\d+(?:[-+].*)?", version or "")
    return version, int(match[1]) if match else None


def _comparable_setting(value: _ResolvedSetting, *, literal_name: bool = False) -> _ResolvedSetting:
    """Keep opaque capture values unavailable for assertion or comparison."""

    def opaque(scalar: str | int | None) -> bool:
        if literal_name and scalar == value.value:
            return _is_redaction_placeholder(scalar)
        return _is_opaque_capture_text(scalar)

    evidence = tuple(item for item in value.evidence if not opaque(item.value))
    if opaque(value.value):
        return ConfigurationValue[str](evidence=evidence)
    return replace(value, evidence=evidence) if evidence != value.evidence else value


def unknown_version(setting: _Value, version: str | None) -> _Value:
    """Retain observed inputs when the capture cannot select a versioned rule."""
    reason = (
        ConfigurationUncertainty.UNSUPPORTED_BROKER_VERSION
        if version
        else ConfigurationUncertainty.BROKER_VERSION_NOT_CAPTURED
    )
    return _unknown(reason, setting.evidence, setting.uncertainties)


def _known(value: str | int, evidence: tuple[ConfigurationEvidence, ...] = ()) -> _Value:
    return ConfigurationValue(value, ConfigurationStatus.KNOWN, evidence, ())


def _state(status: ConfigurationStatus, evidence: tuple[ConfigurationEvidence, ...] = ()) -> _Value:
    return ConfigurationValue(None, status, evidence, ())


def _unknown(
    reason: ConfigurationUncertainty,
    evidence: tuple[ConfigurationEvidence, ...] = (),
    additional: tuple[ConfigurationUncertainty, ...] = (),
) -> _Value:
    return ConfigurationValue(None, ConfigurationStatus.UNKNOWN, evidence, (reason, *additional))


def _entry(
    values: Mapping[str, object],
    key: str,
    source: ConfigurationSource,
    name: str | None = None,
    *,
    minimum: int | None = None,
) -> _Value:
    if key not in values:
        return _state(ConfigurationStatus.UNSET)
    value = values[key]
    if value is not None and type(value) not in (str, int):
        return _unknown(ConfigurationUncertainty.INVALID_VALUE)
    scalar = cast("str | int | None", value)
    evidence = (ConfigurationEvidence(source, key, scalar, name),)
    if scalar is None:
        return _unknown(ConfigurationUncertainty.CAPTURED_NULL, evidence)
    invalid_number = minimum is not None and (type(scalar) is not int or scalar < minimum)
    invalid_duration = (
        key in {"x-message-ttl", "x-expires"} and type(scalar) is int and scalar > _MAX_DECLARED_EXPIRY_MS
    )
    invalid_tag = key in _PLACEMENT_TAG_KEYS and (
        type(scalar) is not str or not scalar or _is_opaque_capture_text(scalar)
    )
    if invalid_number or invalid_duration or invalid_tag:
        return _unknown(ConfigurationUncertainty.INVALID_VALUE, evidence)
    return _known(scalar, evidence)


def _merge(left: _Value, right: _Value, mode: _Merge) -> _Value:
    evidence = (*left.evidence, *right.evidence)
    if (mode == "left" and left.status == ConfigurationStatus.KNOWN) or (
        mode == "right" and right.status == ConfigurationStatus.KNOWN
    ):
        return _known(cast("str | int", left.value if mode == "left" else right.value), evidence)
    uncertainties = (*left.uncertainties, *right.uncertainties)
    if uncertainties:
        return _unknown(uncertainties[0], evidence, uncertainties[1:])
    if ConfigurationStatus.UNSET in {left.status, right.status}:
        selected = right if left.status == ConfigurationStatus.UNSET else left
        return ConfigurationValue(selected.value, selected.status, evidence, ())
    if mode in {"left", "right"}:
        return _known(cast("str | int", left.value if mode == "left" else right.value), evidence)
    if type(left.value) is not int or type(right.value) is not int:
        return _unknown(ConfigurationUncertainty.INVALID_VALUE, evidence)
    maximum = mode == "max" or (mode == "limit" and (left.value < 0 or right.value < 0))
    return _known(max(left.value, right.value) if maximum else min(left.value, right.value), evidence)


def _default(setting: _Value, key: str, value: str | int) -> _Value:
    if setting.status != ConfigurationStatus.UNSET:
        return setting
    return _known(value, (ConfigurationEvidence(ConfigurationSource.BROKER_DEFAULT, key, value),))


def _policy_conflicts(mode: _Merge, regular: _Value, operator: _Value, merged: _Value, captured: _Value) -> bool:
    """Check an effective policy against complete or partially known selections."""
    if merged.status != ConfigurationStatus.UNKNOWN:
        return (captured.status, captured.value) != (merged.status, merged.value)
    if captured.status == ConfigurationStatus.UNKNOWN:
        return False
    # An unknown selection can tighten a known bound, but cannot erase it.
    # Merging the reported result with either known bound must leave it unchanged.
    for selected in (regular, operator):
        if selected.status != ConfigurationStatus.KNOWN:
            continue
        if captured.status == ConfigurationStatus.UNSET:
            return True
        if mode in {"min", "max", "limit"} and _merge(selected, captured, mode).value != captured.value:
            return True
    return False


def _derived(value: str | int, key: str, *inputs: _Value) -> _Value:
    evidence = tuple(item for setting in inputs for item in setting.evidence)
    return _known(value, (*evidence, ConfigurationEvidence(ConfigurationSource.DERIVED, key, value)))


@dataclass(frozen=True)
class _Resolver:
    definitions: ClusterDefinitionsResponse
    queue: ClusterExportQueue
    observed: QueueResponse | None
    selected_policy: str | None
    selection_captured: bool
    queue_type: str
    operator_policies: _OperatorPolicyIndex

    @cached_property
    def _regular(self) -> tuple[_NamedPolicySettings, ...]:
        return tuple(
            (policy.name, policy.definition.root)
            for policy in self.definitions.policies
            if policy.vhost == self.queue.vhost and _apply_to_matches(policy.apply_to, NodeKind.QUEUE, self.queue_type)
        )

    def _selected(self, key: str, *, operator: bool, minimum: int | None) -> _Value:
        if operator and key not in _POLICY_MERGES:
            return _state(ConfigurationStatus.UNSET)
        field: Literal["policy", "operator_policy"] = "operator_policy" if operator else "policy"
        captured = self.selection_captured if not operator else False
        name = self.selected_policy if not operator else None
        if self.observed is not None:
            captured = _policy_selection_captured(self.observed, field)
            name = getattr(self.observed, field)
        source = ConfigurationSource.OPERATOR_POLICY if operator else ConfigurationSource.REGULAR_POLICY
        if captured and name is None:
            return _state(ConfigurationStatus.UNSET)
        section = "parameters" if operator else "policies"
        if section not in self.definitions.model_fields_set:
            return _unknown(
                ConfigurationUncertainty.OPERATOR_POLICY_DEFINITIONS_NOT_CAPTURED
                if operator
                else ConfigurationUncertainty.POLICY_DEFINITIONS_NOT_CAPTURED
            )
        candidates, malformed = (
            self.operator_policies.for_queue_type(self.queue.vhost, self.queue_type)
            if operator
            else (self._regular, frozenset())
        )
        if captured:
            matches = [values for policy_name, values in candidates if policy_name == name]
            if len(matches) != 1 or name in malformed:
                if not operator:
                    queue_id = NodeId(self.queue.vhost, self.queue.name, NodeKind.QUEUE)
                    _observed_user_policy(
                        node_id=queue_id,
                        queue_type=self.queue_type,
                        policies=self.definitions.policies,
                        user_policy_selections={queue_id: name},
                    )
                raise TopologyParseError(
                    f"Selected {field} {name!r} for queue {self.queue.vhost!r}/{self.queue.name!r} "
                    "does not identify exactly one compatible captured policy"
                )
            return _entry(matches[0], key, source, name, minimum=minimum)
        # Without a selector, only eligible definitions can hide a setting.
        if not malformed and not any(
            key in values and _queue_policy_eligible(self.queue_type, values) for _, values in candidates
        ):
            return _state(ConfigurationStatus.UNSET)
        reason = (
            ConfigurationUncertainty.OPERATOR_POLICY_SELECTION_NOT_CAPTURED
            if operator
            else ConfigurationUncertainty.POLICY_SELECTION_NOT_CAPTURED
        )
        return _unknown(ConfigurationUncertainty.INVALID_VALUE if malformed else reason)

    def _policy(self, key: str, *, minimum: int | None) -> _Value:
        regular = self._selected(key, operator=False, minimum=minimum)
        operator = self._selected(key, operator=True, minimum=minimum)
        mode = _POLICY_MERGES.get(key, "left")
        merged = _merge(regular, operator, mode)
        if self.observed is None or "effective_policy_definition" not in self.observed.model_fields_set:
            return merged
        effective = self.observed.effective_policy_definition
        retain_invalid = key in {"member-placement-tag", _SEGMENT_SIZE_KEY}
        if effective is None:
            evidence = merged.evidence
            if key == "member-placement-tag":
                evidence = (*evidence, ConfigurationEvidence(ConfigurationSource.EFFECTIVE_POLICY, key, None))
            return _unknown(
                ConfigurationUncertainty.CAPTURED_NULL,
                evidence,
                merged.uncertainties if retain_invalid else (),
            )
        captured = _entry(effective.root, key, ConfigurationSource.EFFECTIVE_POLICY, minimum=minimum)
        # The effective view can supply missing selection evidence, but cannot
        # repair a selected null or malformed placement tag or segment size.
        if retain_invalid and any(
            reason in (ConfigurationUncertainty.CAPTURED_NULL, ConfigurationUncertainty.INVALID_VALUE)
            for reason in merged.uncertainties
        ):
            reasons = (*merged.uncertainties, *captured.uncertainties)
            if key == _SEGMENT_SIZE_KEY and captured.status == ConfigurationStatus.KNOWN:
                reasons += (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
            return replace(
                merged,
                evidence=(*merged.evidence, *captured.evidence),
                uncertainties=reasons,
            )
        if _policy_conflicts(mode, regular, operator, merged, captured):
            return _unknown(
                ConfigurationUncertainty.CONFLICTING_EVIDENCE,
                (*merged.evidence, *captured.evidence),
                captured.uncertainties if retain_invalid else (),
            )
        return ConfigurationValue(
            captured.value, captured.status, (*merged.evidence, *captured.evidence), captured.uncertainties
        )

    @cached_property
    def _observed_arguments(self) -> Mapping[str, object] | None:
        if self.observed is not None and self.observed.arguments.queue_type == self.queue_type:
            return self.observed.arguments.model_dump(by_alias=True, exclude_unset=True)
        return None

    def _argument(self, key: str, *, minimum: int | None) -> _Value:
        if "arguments" in self.queue.model_fields_set:
            setting = _entry(self.queue.arguments.root, key, ConfigurationSource.QUEUE_ARGUMENT, minimum=minimum)
            return self._check_placement_argument(setting) if key == "x-member-placement-tag" else setting
        observed = self._observed_arguments
        if observed is None or key not in _OBSERVED_ARGUMENT_KEYS.get(self.queue_type, ()):
            return _unknown(ConfigurationUncertainty.ARGUMENTS_NOT_CAPTURED)
        # Earlier serializers discarded these fields, so an omitted key leaves the argument unknown.
        if (
            self.queue_type == "quorum"
            and key in {"x-message-ttl", "x-expires", "x-member-placement-tag"}
            and key not in observed
        ):
            return _unknown(ConfigurationUncertainty.ARGUMENTS_NOT_CAPTURED)
        setting = _entry(observed, key, ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, minimum=minimum)
        choices = _OBSERVED_QUORUM_ARGUMENT_CHOICES.get(key) if self.queue_type == "quorum" else None
        if choices is not None and setting.status == ConfigurationStatus.KNOWN and setting.value not in choices:
            return _unknown(ConfigurationUncertainty.INVALID_VALUE, setting.evidence)
        return setting

    def _check_placement_argument(self, setting: _Value) -> _Value:
        key = "x-member-placement-tag"
        observed = self._observed_arguments
        if observed is None or key not in observed:
            return setting
        captured = _entry(observed, key, ConfigurationSource.OBSERVED_QUEUE_ARGUMENT)
        evidence = (*setting.evidence, *captured.evidence)
        declared = self.queue.arguments.root
        declared_value = declared.get(key)
        if key not in declared or type(declared_value) is not type(observed[key]) or declared_value != observed[key]:
            return _unknown(ConfigurationUncertainty.CONFLICTING_EVIDENCE, evidence)
        return replace(setting, evidence=evidence)

    def setting(self, key: str, mode: _Merge = "min", *, minimum: int | None = None) -> _Value:
        return _merge(self._argument(f"x-{key}", minimum=minimum), self._policy(key, minimum=minimum), mode)
