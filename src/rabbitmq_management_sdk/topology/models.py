"""Define immutable graph values for RabbitMQ topology analysis.

Graph algorithms operate on :class:`NodeId` and :class:`TopologyEdge`.
:class:`ExchangeNode`, :class:`QueueNode`, and :class:`ShovelNode` form an
attribute layer keyed by node identity. An edge records a configured possible
message hop; it does not guarantee that a particular message will traverse it.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property
from math import isfinite
from types import MappingProxyType
from typing import TYPE_CHECKING

from rabbitmq_management_sdk._capture_text import _is_opaque_capture_text, _redact_credential_text
from rabbitmq_management_sdk.exceptions import TopologyValidationError
from rabbitmq_management_sdk.topology.principal_permissions import CapturedUser
from rabbitmq_management_sdk.topology.vhost_permissions import VhostPermissionsInventory

if TYPE_CHECKING:
    from collections.abc import Mapping

_MAX_NETWORK_PORT = 65535
_PLACEMENT_TAG_KEYS = frozenset({"x-member-placement-tag", "member-placement-tag", "quorum_queue_member_placement_tag"})
_PREDECLARED_EXCHANGE_TYPES: Mapping[str, str] = MappingProxyType(
    {
        "": "direct",
        "amq.direct": "direct",
        "amq.fanout": "fanout",
        "amq.headers": "headers",
        "amq.match": "headers",
        "amq.topic": "topic",
    }
)


class NodeKind(StrEnum):
    """Kinds of resources represented as topology graph nodes."""

    EXCHANGE = "exchange"
    QUEUE = "queue"
    SHOVEL = "shovel"


def _require_instance(value: object, expected: type[object], field_name: str) -> None:
    """Raise the public validation error used by all topology value objects."""
    if not isinstance(value, expected):
        raise TopologyValidationError(f"{field_name} must be {expected.__name__}, got {value!r}")


def _require_optional_instance(value: object, expected: type[object], field_name: str) -> None:
    """Validate an optional topology value when it is present."""
    if value is not None:
        _require_instance(value, expected, field_name)


@dataclass(frozen=True, slots=True)
class NodeId:
    """Identify one resource node within a cluster topology.

    ``kind`` is part of the identity because RabbitMQ keeps queues and
    exchanges in separate namespaces, allowing both to share a name within one
    virtual host.

    ``cluster_id`` prevents a later multi-cluster composition from silently
    merging otherwise identical resource coordinates. It contains the
    broker-generated ``internal_cluster_id`` when the export supplies one.
    Independently exported nodes with ``cluster_id=None`` are not globally
    unique and must not be merged by resource coordinates alone.
    """

    vhost: str
    name: str
    kind: NodeKind
    cluster_id: str | None = None

    def __post_init__(self) -> None:
        """Validate every component of the node identity."""
        _require_instance(self.vhost, str, "NodeId.vhost")
        _require_instance(self.name, str, "NodeId.name")
        _require_instance(self.kind, NodeKind, "NodeId.kind")
        _require_optional_instance(self.cluster_id, str, "NodeId.cluster_id")

    def __str__(self) -> str:
        """Return a compact cluster-scoped resource identifier."""
        cluster = f"{self.cluster_id}:" if self.cluster_id is not None else ""
        return f"{self.kind}:{cluster}[{self.vhost}]/{self.name}"  # useful when the vhost is empty


class PolicyKind(StrEnum):
    """Namespaces for regular and operator policies in one vhost."""

    REGULAR = "regular"
    OPERATOR = "operator"


@dataclass(frozen=True, slots=True)
class PolicyId:
    """Identify a policy by its cluster, vhost, kind and name."""

    vhost: str
    name: str
    kind: PolicyKind
    cluster_id: str | None = None

    def __post_init__(self) -> None:
        """Validate policy identity fields."""
        _require_instance(self.vhost, str, "PolicyId.vhost")
        _require_instance(self.name, str, "PolicyId.name")
        _require_instance(self.kind, PolicyKind, "PolicyId.kind")
        _require_optional_instance(self.cluster_id, str, "PolicyId.cluster_id")


@dataclass(frozen=True, slots=True)
class PolicyDeclaration:
    """The policy identity and the selector metadata retained from definitions."""

    id: PolicyId
    pattern: str
    apply_to: str
    priority: int | float

    def __post_init__(self) -> None:
        """Validate retained scalar declaration fields."""
        _require_instance(self.id, PolicyId, "PolicyDeclaration.id")
        _require_instance(self.pattern, str, "PolicyDeclaration.pattern")
        _require_instance(self.apply_to, str, "PolicyDeclaration.apply_to")
        if type(self.priority) not in (int, float) or (
            isinstance(self.priority, float) and not isfinite(self.priority)
        ):
            raise TopologyValidationError("PolicyDeclaration.priority must be a finite number")


class PolicySelectionStatus(StrEnum):
    """Evidence about selection of one policy kind for a resource."""

    SELECTED = "selected"
    NO_SELECTION = "no_selection"
    NOT_CAPTURED = "not_captured"


@dataclass(frozen=True, slots=True)
class PolicySelection:
    """One queue or exchange's observed selection for a single policy kind."""

    resource: NodeId
    kind: PolicyKind
    status: PolicySelectionStatus = PolicySelectionStatus.NOT_CAPTURED
    policy_name: str | None = None

    def __post_init__(self) -> None:
        """Validate resource scope and the presence of a selected name."""
        _require_instance(self.resource, NodeId, "PolicySelection.resource")
        if self.resource.kind not in {NodeKind.QUEUE, NodeKind.EXCHANGE}:
            raise TopologyValidationError("PolicySelection.resource must be a queue or exchange")
        _require_instance(self.kind, PolicyKind, "PolicySelection.kind")
        _require_instance(self.status, PolicySelectionStatus, "PolicySelection.status")
        _require_optional_instance(self.policy_name, str, "PolicySelection.policy_name")
        if (self.status == PolicySelectionStatus.SELECTED) != (self.policy_name is not None) or self.policy_name == "":
            raise TopologyValidationError("PolicySelection requires a nonempty policy name exactly when selected")

    @property
    def policy_id(self) -> PolicyId | None:
        """Return the reported policy identity, even if its declaration is missing."""
        if self.policy_name is None:
            return None
        return PolicyId(self.resource.vhost, self.policy_name, self.kind, self.resource.cluster_id)


@dataclass(frozen=True, slots=True)
class PolicyCoverage:
    """One captured policy declaration and its confirmed resource identities."""

    declaration: PolicyDeclaration
    selected_resources: tuple[NodeId, ...] = ()

    def __post_init__(self) -> None:
        """Validate that selected resource identities stay within policy scope."""
        _require_instance(self.declaration, PolicyDeclaration, "PolicyCoverage.declaration")
        if not isinstance(self.selected_resources, tuple):
            raise TopologyValidationError("PolicyCoverage.selected_resources must be a tuple")
        policy = self.declaration.id
        for resource in self.selected_resources:
            _require_instance(resource, NodeId, "PolicyCoverage.selected_resources")
            if (
                resource.cluster_id != policy.cluster_id
                or resource.vhost != policy.vhost
                or resource.kind not in {NodeKind.QUEUE, NodeKind.EXCHANGE}
            ):
                raise TopologyValidationError("selected resources must be queues or exchanges in the policy's vhost")


class PolicyExchangeReferenceKind(StrEnum):
    """Policy definition keys that name an exchange."""

    ALTERNATE_EXCHANGE = "alternate-exchange"
    DEAD_LETTER_EXCHANGE = "dead-letter-exchange"


class PolicyExchangeReferenceStatus(StrEnum):
    """What the capture establishes about the referenced exchange."""

    PRESENT = "present"
    MISSING = "missing"
    UNDETERMINED = "undetermined"


@dataclass(frozen=True, slots=True)
class PolicyExchangeReference:
    """One declaration-level reference and its captured target status."""

    policy: PolicyId
    kind: PolicyExchangeReferenceKind
    target: NodeId
    status: PolicyExchangeReferenceStatus

    def __post_init__(self) -> None:
        """Validate the policy identity and its same-vhost exchange target."""
        _require_instance(self.policy, PolicyId, "PolicyExchangeReference.policy")
        _require_instance(self.kind, PolicyExchangeReferenceKind, "PolicyExchangeReference.kind")
        _require_instance(self.target, NodeId, "PolicyExchangeReference.target")
        _require_instance(self.status, PolicyExchangeReferenceStatus, "PolicyExchangeReference.status")
        if self.target.kind != NodeKind.EXCHANGE or (self.target.cluster_id, self.target.vhost) != (
            self.policy.cluster_id,
            self.policy.vhost,
        ):
            raise TopologyValidationError("PolicyExchangeReference.target must be an exchange in the policy's vhost")


type _DeclaredPolicySettings = tuple[tuple[str, str | int | None], ...]


@dataclass(frozen=True)
class PolicyInventory:
    """Captured policy declarations, selected settings, references, and selection evidence."""

    policies: tuple[PolicyCoverage, ...] = ()
    selections: tuple[PolicySelection, ...] = ()
    _observed_only_queue_types: tuple[tuple[NodeId, str], ...] = field(default=(), repr=False)
    exchange_references: tuple[PolicyExchangeReference, ...] = ()
    # Omitted keys are absent in a readable definition. A None value masks an
    # explicit null, opaque value, or conflicting values across duplicate rows.
    # Keys retained solely for queue-type applicability also use None.
    # A missing row leaves the definition unknown.
    _tie_settings: tuple[tuple[PolicyId, _DeclaredPolicySettings], ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        """Validate immutable row collections and unique resource/kind pairs."""
        if not isinstance(self.policies, tuple) or any(not isinstance(row, PolicyCoverage) for row in self.policies):
            raise TopologyValidationError("PolicyInventory.policies must be a tuple of PolicyCoverage values")
        if not isinstance(self.selections, tuple) or any(
            not isinstance(row, PolicySelection) for row in self.selections
        ):
            raise TopologyValidationError("PolicyInventory.selections must be a tuple of PolicySelection values")
        if not isinstance(self.exchange_references, tuple) or any(
            not isinstance(row, PolicyExchangeReference) for row in self.exchange_references
        ):
            raise TopologyValidationError(
                "PolicyInventory.exchange_references must be a tuple of PolicyExchangeReference values"
            )
        if len({(row.resource, row.kind) for row in self.selections}) != len(self.selections):
            raise TopologyValidationError("PolicyInventory contains duplicate resource/kind selections")
        if not isinstance(self._tie_settings, tuple):
            raise TopologyValidationError("PolicyInventory setting evidence must be a tuple")
        policies = {row.declaration.id for row in self.policies}
        setting_ids: set[PolicyId] = set()
        pair_length = 2
        for row in self._tie_settings:
            if not isinstance(row, tuple) or len(row) != pair_length:
                raise TopologyValidationError("PolicyInventory setting rows must be pairs")
            policy, settings = row
            if not isinstance(policy, PolicyId) or policy not in policies or policy in setting_ids:
                raise TopologyValidationError("PolicyInventory setting evidence must identify distinct declarations")
            if not isinstance(settings, tuple) or any(
                not isinstance(setting, tuple)
                or len(setting) != pair_length
                or not isinstance(setting[0], str)
                or (setting[1] is not None and type(setting[1]) not in (int, str))
                for setting in settings
            ):
                raise TopologyValidationError("PolicyInventory setting evidence must contain immutable scalar values")
            if len({key for key, _ in settings}) != len(settings):
                raise TopologyValidationError("PolicyInventory setting evidence contains duplicate keys")
            setting_ids.add(policy)

    @cached_property
    def by_policy(self) -> Mapping[PolicyId, PolicyCoverage]:
        """Look up uniquely captured declarations by complete identity."""
        counts = Counter(row.declaration.id for row in self.policies)
        return MappingProxyType({row.declaration.id: row for row in self.policies if counts[row.declaration.id] == 1})

    @property
    def missing_selections(self) -> tuple[PolicySelection, ...]:
        """Return the resource/kind rows whose selection was not captured."""
        return tuple(row for row in self.selections if row.status == PolicySelectionStatus.NOT_CAPTURED)

    def __reduce__(
        self,
    ) -> tuple[
        type[PolicyInventory],
        tuple[
            tuple[PolicyCoverage, ...],
            tuple[PolicySelection, ...],
            tuple[tuple[NodeId, str], ...],
            tuple[PolicyExchangeReference, ...],
            tuple[tuple[PolicyId, _DeclaredPolicySettings], ...],
        ],
    ]:
        """Transfer immutable rows without serializing the derived index."""
        return (
            type(self),
            (
                self.policies,
                self.selections,
                self._observed_only_queue_types,
                self.exchange_references,
                self._tie_settings,
            ),
        )


class EdgeKind(StrEnum):
    """Ways a message can make one configured, directed topology hop."""

    BINDING = "binding"
    """An exchange has a binding hop to a queue or another exchange.

    The edge comes from a binding in the definitions export. Whether a message
    matches that binding depends on its routing key, headers, and exchange
    behavior.
    """

    DEAD_LETTER = "dead_letter"
    """A queue has a possible dead-letter hop to its configured exchange.

    The setting may come from a queue argument or the selected regular user
    policy. That source is configuration provenance, not a separate edge kind;
    the hop occurs only when RabbitMQ dead-letters a message.
    """

    ALTERNATE_EXCHANGE = "alternate_exchange"
    """An exchange has a possible hop to its alternate exchange.

    The setting may come from an exchange argument or the selected regular
    user policy. The hop occurs only when the original exchange cannot route a
    message.
    """

    SHOVEL = "shovel"
    """A confirmed shovel hop involving a queue or exchange.

    A shovel is represented as two independent possible hops:

    * source resource -> shovel, when the source is confirmed local and fixed;
    * shovel -> destination resource, when the destination is confirmed local
      and fixed.

    Either endpoint may be remote, unresolved, or dynamically addressed, so a
    shovel can contribute zero, one, or two graph edges.
    """


@dataclass(frozen=True, slots=True)
class ExchangeNode:
    """Represent an exchange and the attributes retained by the graph.

    Attributes:
        id: Cluster-scoped exchange identity.
        exchange_type: Open string containing a built-in, plugin-provided, or
            operator-defined exchange type.
        internal: Whether publishers are prohibited from publishing directly
            to the exchange.
        durable: Whether the exchange survives broker restarts.
        alternate_exchange_policy_unknown: Whether missing policy evidence
            leaves a possible policy-derived alternate exchange unresolved.
        alternate_exchange_arguments_unknown: Whether an omitted argument map
            could hide a directly configured alternate exchange.
    """

    id: NodeId
    exchange_type: str
    internal: bool
    durable: bool
    alternate_exchange_policy_unknown: bool = False
    alternate_exchange_arguments_unknown: bool = False

    def __post_init__(self) -> None:
        """Validate exchange attributes and node kind."""
        _require_instance(self.id, NodeId, "ExchangeNode.id")
        _require_instance(self.exchange_type, str, "ExchangeNode.exchange_type")
        _require_instance(self.internal, bool, "ExchangeNode.internal")
        _require_instance(self.durable, bool, "ExchangeNode.durable")
        _require_instance(
            self.alternate_exchange_policy_unknown, bool, "ExchangeNode.alternate_exchange_policy_unknown"
        )
        _require_instance(
            self.alternate_exchange_arguments_unknown, bool, "ExchangeNode.alternate_exchange_arguments_unknown"
        )
        if self.id.kind != NodeKind.EXCHANGE:
            raise TopologyValidationError(f"ExchangeNode.id.kind must be NodeKind.EXCHANGE, got {self.id.kind!r}")

    @property
    def is_default(self) -> bool:
        """Whether this is the virtual host's nameless default exchange."""
        return self.id.name == ""


@dataclass(frozen=True, slots=True)
class ConfigurationEvidence:
    """One captured or derived input to a queue configuration setting.

    Attributes:
        source: Origin of the value; no credentials or arbitrary JSON are stored.
        key: Exact argument/policy key, or a documented derivation name.
        value: Captured scalar, including an explicitly captured null.
        policy_name: Selected policy name when known.
    """

    source: ConfigurationSource
    key: str
    value: str | int | None
    policy_name: str | None = None

    def __post_init__(self) -> None:
        """Validate immutable scalar evidence."""
        _require_instance(self.source, ConfigurationSource, "ConfigurationEvidence.source")
        _require_instance(self.key, str, "ConfigurationEvidence.key")
        _require_optional_instance(self.policy_name, str, "ConfigurationEvidence.policy_name")
        if self.value is not None and type(self.value) not in (str, int):
            raise TopologyValidationError("ConfigurationEvidence.value must be str, int, or None")
        if self.key in _PLACEMENT_TAG_KEYS and isinstance(self.value, str):
            object.__setattr__(self, "value", _redact_credential_text(self.value))


class ConfigurationSource(StrEnum):
    """Origins retained by queue configuration resolution."""

    QUEUE_ARGUMENT = "queue_argument"
    OBSERVED_QUEUE_ARGUMENT = "observed_queue_argument"
    REGULAR_POLICY = "regular_policy"
    OPERATOR_POLICY = "operator_policy"
    EFFECTIVE_POLICY = "effective_policy"
    BROKER_DEFAULT = "broker_default"
    DERIVED = "derived"


class ConfigurationStatus(StrEnum):
    """Distinguish resolved, absent, uncertain, and inapplicable settings."""

    KNOWN = "known"
    UNSET = "unset"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class ConfigurationUncertainty(StrEnum):
    """Reasons captured configuration cannot resolve a setting."""

    CONFIGURATION_NOT_CAPTURED = "configuration_not_captured"
    BROKER_VERSION_NOT_CAPTURED = "broker_version_not_captured"
    UNSUPPORTED_BROKER_VERSION = "unsupported_broker_version"
    POLICY_SELECTION_NOT_CAPTURED = "policy_selection_not_captured"
    OPERATOR_POLICY_SELECTION_NOT_CAPTURED = "operator_policy_selection_not_captured"
    BROKER_DEFAULT_NOT_CAPTURED = "broker_default_not_captured"
    STREAM_CREATION_CONFIGURATION_NOT_CAPTURED = "stream_creation_configuration_not_captured"
    CAPTURED_NULL = "captured_null"
    INVALID_VALUE = "invalid_value"
    CONFLICTING_EVIDENCE = "conflicting_evidence"
    ARGUMENTS_NOT_CAPTURED = "arguments_not_captured"
    OBSERVATIONS_NOT_CAPTURED = "observations_not_captured"
    POLICY_DEFINITIONS_NOT_CAPTURED = "policy_definitions_not_captured"
    OPERATOR_POLICY_DEFINITIONS_NOT_CAPTURED = "operator_policy_definitions_not_captured"
    UNSUPPORTED_QUEUE_TYPE = "unsupported_queue_type"


@dataclass(frozen=True, slots=True)
class ConfigurationValue[T: str | int]:
    """A typed configuration result with canonical evidence and uncertainty.

    ``unset`` means captured inputs establish absence. ``unknown`` must not be
    interpreted as disabled. A known negative delivery limit means unlimited.
    """

    value: T | None = None
    status: ConfigurationStatus = ConfigurationStatus.UNKNOWN
    evidence: tuple[ConfigurationEvidence, ...] = ()
    uncertainties: tuple[ConfigurationUncertainty, ...] = (ConfigurationUncertainty.CONFIGURATION_NOT_CAPTURED,)

    def __post_init__(self) -> None:
        """Validate result state and canonicalize its immutable evidence."""
        _require_instance(self.status, ConfigurationStatus, "ConfigurationValue.status")
        if self.value is not None and type(self.value) not in (str, int):
            raise TopologyValidationError("ConfigurationValue.value must be str, int, or None")
        if (self.status == ConfigurationStatus.KNOWN) != (self.value is not None):
            raise TopologyValidationError("ConfigurationValue known status requires a value")
        if not isinstance(self.evidence, tuple) or any(
            not isinstance(item, ConfigurationEvidence) for item in self.evidence
        ):
            raise TopologyValidationError("ConfigurationValue.evidence must be a tuple of ConfigurationEvidence")
        if not isinstance(self.uncertainties, tuple) or any(
            not isinstance(item, ConfigurationUncertainty) for item in self.uncertainties
        ):
            raise TopologyValidationError(
                "ConfigurationValue.uncertainties must be a tuple of ConfigurationUncertainty"
            )
        if (self.status == ConfigurationStatus.UNKNOWN) != bool(self.uncertainties):
            raise TopologyValidationError("ConfigurationValue unknown status requires uncertainties exclusively")
        object.__setattr__(
            self,
            "evidence",
            tuple(
                sorted(
                    set(self.evidence),
                    key=lambda item: (item.source.value, item.key, repr(item.value), item.policy_name or ""),
                )
            ),
        )
        object.__setattr__(self, "uncertainties", tuple(sorted(set(self.uncertainties), key=lambda item: item.value)))


def _stream_arguments_conflict(declared: ConfigurationValue[int], observed: ConfigurationValue[int]) -> bool:
    """Compare explicit values, including captured nulls and out-of-range integers."""
    if declared.value is not None and observed.value is not None:
        return declared.value != observed.value
    # Each captured argument contributes one entry. Omission contributes none.
    if not declared.evidence or not observed.evidence:
        return False
    return declared.evidence[0].value != observed.evidence[0].value


@dataclass(frozen=True, slots=True)
class _StreamCreationSetting(ConfigurationValue[int]):
    """Applied state and independent declaration and observation inputs."""

    declared_argument: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    observed_argument: ConfigurationValue[int] = field(default_factory=ConfigurationValue)

    def __post_init__(self) -> None:
        """Validate the applied state and both immutable integer inputs."""
        ConfigurationValue.__post_init__(self)
        setting = type(self).__name__
        if self.value is not None and type(self.value) is not int:
            raise TopologyValidationError(f"{setting}.value must be an integer")
        for name, argument in (
            ("declared_argument", self.declared_argument),
            ("observed_argument", self.observed_argument),
        ):
            _require_instance(argument, ConfigurationValue, f"{setting}.{name}")
            if argument.value is not None and type(argument.value) is not int:
                raise TopologyValidationError(f"{setting}.{name} value must be an integer")

    @property
    def arguments_conflict(self) -> bool:
        """Whether the declaration and matching observation report different explicit values."""
        return _stream_arguments_conflict(self.declared_argument, self.observed_argument)


@dataclass(frozen=True, slots=True)
class StreamInitialOffset(_StreamCreationSetting):
    """Applied offset status and per-source evidence for the creation argument.

    ``declared_argument`` and ``observed_argument`` describe the captured
    inputs independently of broker-version applicability. A known input is a
    captured integer. An unset input means the inspected map omitted the key.
    """


@dataclass(frozen=True, slots=True)
class StreamSegmentSize(_StreamCreationSetting):
    """Maximum segment size inputs in bytes, including current policy evidence.

    The applied setting remains unknown without creation history. Current
    policies can differ from both arguments without an argument conflict.
    """


_QUORUM_RETRY_TYPES = frozenset({"disabled", "all", "failed", "returned"})
_EFFECTIVE_DEAD_LETTER_STRATEGIES = frozenset({"disabled", "at-most-once", "at-least-once"})


@dataclass(frozen=True, slots=True)
class QuorumDeliveryConfiguration:
    """Queue-level delivery configuration for captured RabbitMQ 4.2, 4.3, and 4.4.

    Timeouts and retry bounds use milliseconds. Consumer-level overrides and
    runtime activity are outside this value. Missing global timeout settings
    stay unknown. The configured retry selector is retained separately from
    its effective selector, which can be disabled by an absent minimum.
    """

    broker_version: str | None = None
    configured_retry_type: ConfigurationValue[str] = field(default_factory=ConfigurationValue)
    delayed_retry_type: ConfigurationValue[str] = field(default_factory=ConfigurationValue)
    delayed_retry_min: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    delayed_retry_max: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    delivery_limit: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    delivery_count_basis: ConfigurationValue[str] = field(default_factory=ConfigurationValue)
    consumer_timeout: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    consumer_disconnected_timeout: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    dead_letter_exchange: ConfigurationValue[str] = field(default_factory=ConfigurationValue)
    dead_letter_strategy: ConfigurationValue[str] = field(default_factory=ConfigurationValue)
    overflow: ConfigurationValue[str] = field(default_factory=ConfigurationValue)
    effective_dead_letter_strategy: ConfigurationValue[str] = field(default_factory=ConfigurationValue)

    def __post_init__(self) -> None:
        """Validate setting types independently of queue identity."""
        _require_optional_instance(self.broker_version, str, "QuorumDeliveryConfiguration.broker_version")
        for name in (
            "configured_retry_type",
            "delayed_retry_type",
            "delivery_count_basis",
            "dead_letter_exchange",
            "dead_letter_strategy",
            "overflow",
            "effective_dead_letter_strategy",
            "delayed_retry_min",
            "delayed_retry_max",
            "delivery_limit",
            "consumer_timeout",
            "consumer_disconnected_timeout",
        ):
            setting = getattr(self, name)
            _require_instance(setting, ConfigurationValue, f"QuorumDeliveryConfiguration.{name}")
            expected = (
                int
                if name
                in {
                    "delayed_retry_min",
                    "delayed_retry_max",
                    "delivery_limit",
                    "consumer_timeout",
                    "consumer_disconnected_timeout",
                }
                else str
            )
            if setting.value is not None and type(setting.value) is not expected:
                raise TopologyValidationError(f"QuorumDeliveryConfiguration.{name} has an invalid value type")
            if type(setting.value) is int and name != "delivery_limit":
                minimum = 1 if name in {"delayed_retry_min", "delayed_retry_max"} else 0
                if setting.value < minimum:
                    raise TopologyValidationError(f"QuorumDeliveryConfiguration.{name} has an invalid duration")
        domains = {
            "configured_retry_type": _QUORUM_RETRY_TYPES,
            "delayed_retry_type": _QUORUM_RETRY_TYPES,
            "delivery_count_basis": {"acquired", "failed"},
            "dead_letter_strategy": {"at-most-once", "at-least-once"},
            "overflow": {"drop-head", "reject-publish"},
            "effective_dead_letter_strategy": _EFFECTIVE_DEAD_LETTER_STRATEGIES,
        }
        for name, domain in domains.items():
            if (value := getattr(self, name).value) is not None and value not in domain:
                raise TopologyValidationError(f"QuorumDeliveryConfiguration.{name} has an invalid value")


@dataclass(frozen=True, slots=True)
class QuorumPlacementDefault:
    """Offline evidence of the broker's ``quorum_queue_member_placement_tag`` setting.

    A captured ``None`` establishes that the application setting is unset.
    Omit the evidence when the broker setting was not captured.
    """

    tag_key: str | None

    def __post_init__(self) -> None:
        """Validate the exact captured application setting."""
        if self.tag_key is not None and (type(self.tag_key) is not str or not self.tag_key):
            raise TopologyValidationError("QuorumPlacementDefault.tag_key must be a nonempty string or None")
        if self.tag_key is not None:
            object.__setattr__(self, "tag_key", _redact_credential_text(self.tag_key))


@dataclass(frozen=True, slots=True)
class QuorumPlacement:
    """Management API placement evidence for one quorum queue.

    Broker node names are exact and ordered lexically. An empty or missing
    member list cannot establish group size. An explicit empty online list
    records zero reported online members. The leader can be absent or offline.
    """

    members: tuple[str, ...] | None = None
    leader: str | None = None
    online_members: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        """Validate captured identities and canonicalize lists."""
        for field_name in ("members", "online_members"):
            names = getattr(self, field_name)
            if names is None:
                continue
            if not isinstance(names, tuple) or any(not isinstance(name, str) or not name for name in names):
                raise TopologyValidationError(f"QuorumPlacement.{field_name} must be a tuple of nonempty strings")
            if len(set(names)) != len(names):
                raise TopologyValidationError(f"QuorumPlacement.{field_name} cannot contain duplicate names")
            object.__setattr__(self, field_name, tuple(sorted(names)))
        if self.leader is not None and (not isinstance(self.leader, str) or not self.leader):
            raise TopologyValidationError("QuorumPlacement.leader must be a nonempty string or None")
        if self.members:
            members = set(self.members)
            if self.leader is not None and self.leader not in members:
                raise TopologyValidationError("QuorumPlacement.leader must belong to members")
            if not members.issuperset(self.online_members or ()):
                raise TopologyValidationError("QuorumPlacement.online_members must belong to members")


@dataclass(frozen=True, slots=True)
class QueueLimitsConfiguration:
    """Captured queue limits and stream retention, with separate units.

    The length limit counts messages. Size limits are in bytes, and time
    values are in milliseconds. Stream settings include log retention and
    captured inputs for the creation-time segment size and initial log offset.
    """

    broker_version: str | None = None
    max_length: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    max_length_bytes: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    overflow: ConfigurationValue[str] = field(default_factory=ConfigurationValue)
    message_ttl_ms: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    queue_expiry_ms: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    stream_max_age_ms: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    stream_max_length_bytes: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    stream_max_segment_size_bytes: ConfigurationValue[int] = field(default_factory=ConfigurationValue)
    stream_initial_offset: StreamInitialOffset = field(default_factory=StreamInitialOffset)

    def __post_init__(self) -> None:
        """Check the scalar type of each frozen configuration value."""
        _require_optional_instance(self.broker_version, str, "QueueLimitsConfiguration.broker_version")
        _require_instance(
            self.stream_initial_offset, StreamInitialOffset, "QueueLimitsConfiguration.stream_initial_offset"
        )
        for name in (
            "max_length",
            "max_length_bytes",
            "overflow",
            "message_ttl_ms",
            "queue_expiry_ms",
            "stream_max_age_ms",
            "stream_max_length_bytes",
            "stream_max_segment_size_bytes",
        ):
            setting = getattr(self, name)
            _require_instance(setting, ConfigurationValue, f"QueueLimitsConfiguration.{name}")
            if setting.value is not None and type(setting.value) is not (str if name == "overflow" else int):
                raise TopologyValidationError(f"QueueLimitsConfiguration.{name} has the wrong scalar type")


@dataclass(frozen=True, slots=True)
class QueueNode:
    """Represent a queue and the attributes retained by the graph.

    Attributes:
        id: Cluster-scoped queue identity.
        queue_type: Open string containing the queue implementation type, such
            as ``classic``, ``quorum``, or ``stream``.
        durable: Whether the queue survives broker restarts.
        replication_factor: Captured quorum membership count, including the
            leader. ``None`` means unknown or a non-quorum queue. This is not
            the number of online members or a physical disk-write estimate.
        quorum_delivery: Frozen queue-level delivery evidence for quorum queues.
            ``None`` means this configuration was not captured.
        quorum_placement: Frozen member, leader, and online evidence for
            quorum queues. Nonempty membership supplies the replication factor.
        queue_limits: Frozen limits and retention evidence, if captured.
        exclusive: Observed queue exclusivity. ``None`` means it was not
            established by a compatible queue observation.
        dead_letter_route_unknown: Whether missing capture evidence prevents
            resolving a dead-letter route.
        unresolved_dead_letter_exchange: Exchange name retained when the
            route is unknown, if captured.
        classic_dead_letter_exchange: Retained configured DLX evidence for a
            classic queue, when available. Quorum evidence lives in quorum_delivery.
        dead_letter_routing_key_conflict: Whether concrete policy values
            disagree about the routing-key override for an established DLX.
        quorum_member_placement_tag: Current configured tag key and its
            evidence, independent of observed member placement.
    """

    id: NodeId
    queue_type: str
    durable: bool
    replication_factor: int | None = None
    quorum_delivery: QuorumDeliveryConfiguration | None = None
    quorum_placement: QuorumPlacement | None = None
    queue_limits: QueueLimitsConfiguration | None = None
    exclusive: bool | None = None
    dead_letter_route_unknown: bool = False
    unresolved_dead_letter_exchange: str | None = None
    classic_dead_letter_exchange: ConfigurationValue[str] | None = None
    dead_letter_routing_key_conflict: bool = False
    quorum_member_placement_tag: ConfigurationValue[str] | None = None

    def __post_init__(self) -> None:
        """Validate queue attributes and node kind."""
        _require_instance(self.id, NodeId, "QueueNode.id")
        _require_instance(self.queue_type, str, "QueueNode.queue_type")
        _require_instance(self.durable, bool, "QueueNode.durable")
        _require_optional_instance(self.exclusive, bool, "QueueNode.exclusive")
        self._validate_dead_letter_route()
        _require_optional_instance(self.quorum_delivery, QuorumDeliveryConfiguration, "QueueNode.quorum_delivery")
        if self.quorum_delivery is not None and self.queue_type != "quorum":
            raise TopologyValidationError("QueueNode.quorum_delivery requires a quorum queue")
        self._validate_quorum_member_placement_tag()
        self._validate_limits()
        if self.id.kind != NodeKind.QUEUE:
            raise TopologyValidationError(f"QueueNode.id.kind must be NodeKind.QUEUE, got {self.id.kind!r}")
        if self.replication_factor is not None:
            if type(self.replication_factor) is not int or self.replication_factor < 1:
                raise TopologyValidationError("QueueNode.replication_factor must be a positive int or None")
            if self.queue_type != "quorum":
                raise TopologyValidationError("QueueNode.replication_factor requires a quorum queue")
        _require_optional_instance(self.quorum_placement, QuorumPlacement, "QueueNode.quorum_placement")
        if self.quorum_placement is not None:
            if self.queue_type != "quorum":
                raise TopologyValidationError("QueueNode.quorum_placement requires a quorum queue")
            if self.quorum_placement.members:
                member_count = len(self.quorum_placement.members)
                if self.replication_factor is not None and self.replication_factor != member_count:
                    raise TopologyValidationError("QueueNode.replication_factor must match captured membership")
                object.__setattr__(self, "replication_factor", member_count)
            elif self.replication_factor is not None:
                reported_members = set(self.quorum_placement.online_members or ())
                if self.quorum_placement.leader is not None:
                    reported_members.add(self.quorum_placement.leader)
                if len(reported_members) > self.replication_factor:
                    raise TopologyValidationError("QueueNode.replication_factor cannot be below reported membership")

    def _validate_quorum_member_placement_tag(self) -> None:
        tag = self.quorum_member_placement_tag
        _require_optional_instance(tag, ConfigurationValue, "QueueNode.quorum_member_placement_tag")
        if tag is None:
            return
        if self.queue_type != "quorum":
            raise TopologyValidationError("QueueNode.quorum_member_placement_tag requires a quorum queue")
        if tag.value is not None and (type(tag.value) is not str or not tag.value):
            raise TopologyValidationError("QueueNode.quorum_member_placement_tag requires a nonempty string value")
        if _is_opaque_capture_text(tag.value):
            raise TopologyValidationError("QueueNode.quorum_member_placement_tag cannot use an opaque key")

    def _validate_dead_letter_route(self) -> None:
        """Validate the evidence retained for unresolved dead-letter routes."""
        _require_instance(self.dead_letter_route_unknown, bool, "QueueNode.dead_letter_route_unknown")
        _require_instance(self.dead_letter_routing_key_conflict, bool, "QueueNode.dead_letter_routing_key_conflict")
        _require_optional_instance(
            self.unresolved_dead_letter_exchange, str, "QueueNode.unresolved_dead_letter_exchange"
        )
        if self.unresolved_dead_letter_exchange is not None and not self.dead_letter_route_unknown:
            raise TopologyValidationError("QueueNode.unresolved_dead_letter_exchange requires an unknown route")
        setting = self.classic_dead_letter_exchange
        if setting is not None:
            _require_instance(setting, ConfigurationValue, "QueueNode.classic_dead_letter_exchange")
            if self.queue_type != "classic" or (setting.value is not None and type(setting.value) is not str):
                raise TopologyValidationError(
                    "QueueNode.classic_dead_letter_exchange requires classic queue DLX evidence"
                )

    def _validate_limits(self) -> None:
        """Keep the quorum overflow evidence consistent on manually built nodes."""
        _require_optional_instance(self.queue_limits, QueueLimitsConfiguration, "QueueNode.queue_limits")
        if self.queue_type == "quorum" and self.queue_limits is not None:
            overflow = self.quorum_delivery.overflow if self.quorum_delivery is not None else ConfigurationValue()
            if self.queue_limits.overflow != overflow:
                raise TopologyValidationError("QueueNode.queue_limits.overflow must match quorum delivery evidence")


class ShovelAckMode(StrEnum):
    """Source acknowledgement mode captured for a dynamic shovel."""

    ON_CONFIRM = "on-confirm"
    ON_PUBLISH = "on-publish"
    NO_ACK = "no-ack"
    UNKNOWN = "unknown"


class ShovelAckSource(StrEnum):
    """How the acknowledgement mode was established."""

    EXPLICIT = "explicit"
    BROKER_DEFAULT = "broker_default"
    INVALID_VALUE = "invalid_value"
    UNKNOWN = "unknown"


class ShovelAckTiming(StrEnum):
    """Configured acknowledgement timing relative to the destination."""

    AFTER_DESTINATION_CONFIRM = "after_destination_confirm"
    AFTER_DESTINATION_PUBLISH = "after_destination_publish"
    AUTOMATIC = "automatic"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ShovelAcknowledgement:
    """Credential-free source acknowledgement evidence."""

    mode: ShovelAckMode = ShovelAckMode.UNKNOWN
    source: ShovelAckSource = ShovelAckSource.UNKNOWN

    def __post_init__(self) -> None:
        """Validate the mode and its origin without echoing supplied values."""
        if not isinstance(self.mode, ShovelAckMode) or not isinstance(self.source, ShovelAckSource):
            raise TopologyValidationError("ShovelAcknowledgement requires a ShovelAckMode and ShovelAckSource")
        if (self.mode != ShovelAckMode.UNKNOWN) != (
            self.source in {ShovelAckSource.EXPLICIT, ShovelAckSource.BROKER_DEFAULT}
        ):
            raise TopologyValidationError("ShovelAcknowledgement mode and source must agree")
        if self.source == ShovelAckSource.BROKER_DEFAULT and self.mode != ShovelAckMode.ON_CONFIRM:
            raise TopologyValidationError("ShovelAcknowledgement broker default must be on-confirm")

    @property
    def timing(self) -> ShovelAckTiming:
        """Return the source acknowledgement behavior implied by the mode."""
        return {
            ShovelAckMode.ON_CONFIRM: ShovelAckTiming.AFTER_DESTINATION_CONFIRM,
            ShovelAckMode.ON_PUBLISH: ShovelAckTiming.AFTER_DESTINATION_PUBLISH,
            ShovelAckMode.NO_ACK: ShovelAckTiming.AUTOMATIC,
            ShovelAckMode.UNKNOWN: ShovelAckTiming.UNKNOWN,
        }[self.mode]


class ShovelTransport(StrEnum):
    """Configured transport evidence for a candidate or endpoint."""

    LOCAL = "local"
    NETWORK_AMQP = "network_amqp"
    NETWORK_AMQPS = "network_amqps"
    MIXED = "mixed"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ShovelEndpointTransport:
    """Transport classifications in captured candidate order, with duplicates."""

    candidates: tuple[ShovelTransport, ...] = ()

    def __post_init__(self) -> None:
        """Validate per-candidate facts without echoing supplied values."""
        if not isinstance(self.candidates, tuple) or any(
            not isinstance(candidate, ShovelTransport) or candidate == ShovelTransport.MIXED
            for candidate in self.candidates
        ):
            raise TopologyValidationError("ShovelEndpointTransport requires individual candidate classifications")

    @property
    def kind(self) -> ShovelTransport:
        """Summarize the endpoint's configured transports."""
        known = set(self.candidates) - {ShovelTransport.UNKNOWN}
        if len(known) > 1:
            return ShovelTransport.MIXED
        if ShovelTransport.UNKNOWN in self.candidates:
            return ShovelTransport.UNKNOWN
        return next(iter(known), ShovelTransport.UNKNOWN)


@dataclass(frozen=True, slots=True)
class EndpointAuthority:
    """Credential-free network authority for one AMQP endpoint candidate.

    ``host=None`` represents a hostless URI. Scheme and host casing are
    canonicalized here so independently parsed equivalent authorities compare
    equally. The port is normalized to the scheme's default when the URI
    omits it. Interpret transport using the separate endpoint evidence.
    """

    scheme: str
    host: str | None
    port: int

    def __post_init__(self) -> None:
        """Validate the normalized, credential-free authority."""
        _require_instance(self.scheme, str, "EndpointAuthority.scheme")
        _require_optional_instance(self.host, str, "EndpointAuthority.host")
        if not isinstance(self.port, int) or isinstance(self.port, bool):
            raise TopologyValidationError(f"EndpointAuthority.port must be int, got {self.port!r}")
        scheme = self.scheme.casefold()
        host = self.host.casefold() if self.host is not None else None
        if not scheme:
            raise TopologyValidationError("EndpointAuthority.scheme must not be empty")
        if host == "":
            raise TopologyValidationError("EndpointAuthority.host must be a non-empty str or None")
        if not 1 <= self.port <= _MAX_NETWORK_PORT:
            raise TopologyValidationError(f"EndpointAuthority.port must be between 1 and 65535, got {self.port!r}")
        object.__setattr__(self, "scheme", scheme)
        object.__setattr__(self, "host", host)


@dataclass(frozen=True, slots=True)
class ResourceEndpoint:
    """Normalized evidence for one side of a shovel.

    This value deliberately retains enough credential-free connection and
    resource information for a later offline multi-cluster composer. It does
    not assign a remote ``cluster_id``: only explicit operator-supplied
    mappings may do that.

    ``authorities=None`` means the connection candidates could not be
    normalized. An empty tuple is reserved for the in-cluster ``local``
    protocol. A non-empty tuple contains every candidate from the shovel's
    failover list. ``is_confirmed_local`` is true only when both its vhost and
    normalized authority evidence are known and admit the endpoint to the
    current cluster graph; false means unconfirmed, not necessarily remote.
    ``transport`` is independent of locality and can retain individual
    classifications when authority normalization fails for the full set.
    """

    protocol: str | None
    authorities: tuple[EndpointAuthority, ...] | None
    vhost: str | None
    resource_name: str | None
    resource_kind: NodeKind | None
    routing_key: str | None
    is_confirmed_local: bool = False
    transport: ShovelEndpointTransport = ShovelEndpointTransport()

    def __post_init__(self) -> None:
        """Validate normalized endpoint evidence."""
        _require_optional_instance(self.protocol, str, "ResourceEndpoint.protocol")
        _require_optional_instance(self.vhost, str, "ResourceEndpoint.vhost")
        _require_optional_instance(self.resource_name, str, "ResourceEndpoint.resource_name")
        _require_optional_instance(self.resource_kind, NodeKind, "ResourceEndpoint.resource_kind")
        _require_optional_instance(self.routing_key, str, "ResourceEndpoint.routing_key")
        _require_instance(self.is_confirmed_local, bool, "ResourceEndpoint.is_confirmed_local")
        if not isinstance(self.transport, ShovelEndpointTransport):
            raise TopologyValidationError("ResourceEndpoint.transport must be ShovelEndpointTransport")
        if self.authorities is not None:
            if not isinstance(self.authorities, tuple):
                raise TopologyValidationError(
                    f"ResourceEndpoint.authorities must be a tuple or None, got {self.authorities!r}"
                )
            for authority in self.authorities:
                _require_instance(authority, EndpointAuthority, "ResourceEndpoint.authorities")
            if not self.authorities and self.protocol != "local":
                raise TopologyValidationError("ResourceEndpoint.authorities may be empty only when protocol is 'local'")
        if (self.resource_name is None) != (self.resource_kind is None):
            raise TopologyValidationError(
                "ResourceEndpoint.resource_name and resource_kind must either both be present or both be None"
            )
        if self.resource_kind not in {None, NodeKind.EXCHANGE, NodeKind.QUEUE}:
            raise TopologyValidationError(
                "ResourceEndpoint.resource_kind must be NodeKind.EXCHANGE, NodeKind.QUEUE, or None, "
                f"got {self.resource_kind!r}"
            )
        if self.routing_key is not None and self.resource_kind != NodeKind.EXCHANGE:
            raise TopologyValidationError("ResourceEndpoint.routing_key is only valid for exchange endpoints")
        if self.is_confirmed_local and self.vhost is None:
            raise TopologyValidationError("ResourceEndpoint.is_confirmed_local requires a known ResourceEndpoint.vhost")
        if self.is_confirmed_local and self.authorities is None:
            raise TopologyValidationError(
                "ResourceEndpoint.is_confirmed_local requires normalized ResourceEndpoint.authorities"
            )


@dataclass(frozen=True, slots=True)
class ShovelNode:
    """Represent a shovel and its normalized endpoint evidence.

    Attributes:
        id: Cluster-scoped shovel identity.
        source: Normalized source connection and resource evidence.
        destination: Normalized destination connection and resource evidence.
        acknowledgement: Source acknowledgement mode and its provenance.
    """

    id: NodeId
    source: ResourceEndpoint
    destination: ResourceEndpoint
    acknowledgement: ShovelAcknowledgement = ShovelAcknowledgement()

    def __post_init__(self) -> None:
        """Validate endpoint metadata and shovel node identity."""
        _require_instance(self.id, NodeId, "ShovelNode.id")
        _require_instance(self.source, ResourceEndpoint, "ShovelNode.source")
        _require_instance(self.destination, ResourceEndpoint, "ShovelNode.destination")
        if not isinstance(self.acknowledgement, ShovelAcknowledgement):
            raise TopologyValidationError("ShovelNode.acknowledgement must be ShovelAcknowledgement")
        if self.id.kind != NodeKind.SHOVEL:
            raise TopologyValidationError(f"ShovelNode.id.kind must be NodeKind.SHOVEL, got {self.id.kind!r}")

    @property
    def is_cross_vhost(self) -> bool | None:
        """Return whether the shovel crosses a virtual-host boundary.

        ``None`` means at least one endpoint virtual host could not be resolved.
        The value is derived from the source and destination endpoints so it
        cannot drift out of sync with their metadata.
        """
        if self.source.vhost is None or self.destination.vhost is None:
            return None
        return self.source.vhost != self.destination.vhost

    @property
    def has_unconfirmed_endpoint(self) -> bool:
        """Whether either endpoint has not been confirmed as local.

        ``False`` on either endpoint's ``is_confirmed_local`` field means
        normalized URI and vhost evidence plus the supplied host mapping could
        not establish locality. It is not proof that the endpoint belongs to
        another cluster.
        """
        return not self.source.is_confirmed_local or not self.destination.is_confirmed_local


TopologyNode = ExchangeNode | QueueNode | ShovelNode
"""Any resource node contained by :class:`ClusterTopology`."""


@dataclass(frozen=True, slots=True)
class TopologyEdge:
    """Represent one configured possible message hop in the topology graph.

    The edge records configuration evidence, not a runtime-delivery guarantee.
    Whether a message follows it can depend on routing keys, headers,
    dead-letter conditions, or shovel runtime state.

    Every non-shovel relationship is local to one cluster and virtual host.
    Shovel relationships may cross either boundary when a later federated
    topology composition supplies explicit remote-cluster evidence.

    Attributes:
        source: Identity of the edge's origin.
        target: Identity of the edge's destination.
        kind: Relationship represented by the edge.
        routing_key: Captured key for a binding, configured dead-letter
            override, or exchange shovel endpoint. ``None`` means no fixed key
            was captured or the field is inapplicable; it does not imply that
            runtime messages have no routing key. An empty string remains a
            distinct, meaningful RabbitMQ routing key.
        arguments: Canonical, key-sorted JSON for binding arguments. It is
            ``None`` for omitted or empty binding maps and for other edge
            kinds. Explicit JSON ``null`` values within a map are preserved.
        arguments_captured: Whether the binding argument map was supplied,
            including an explicit empty object. Edge identity uses the source,
            target, kind, routing key, and normalized arguments.
    """

    source: NodeId
    target: NodeId
    kind: EdgeKind
    routing_key: str | None = None
    arguments: str | None = None
    arguments_captured: bool = field(default=False, compare=False, kw_only=True)

    def __post_init__(self) -> None:
        """Validate endpoint kinds and edge-specific optional fields."""
        _require_instance(self.source, NodeId, "TopologyEdge.source")
        _require_instance(self.target, NodeId, "TopologyEdge.target")
        _require_instance(self.kind, EdgeKind, "TopologyEdge.kind")
        _require_optional_instance(self.routing_key, str, "TopologyEdge.routing_key")
        _require_optional_instance(self.arguments, str, "TopologyEdge.arguments")
        _require_instance(self.arguments_captured, bool, "TopologyEdge.arguments_captured")

        source_kind, target_kind = self.source.kind, self.target.kind
        valid_kinds_by_edge = {
            EdgeKind.BINDING: (source_kind == NodeKind.EXCHANGE and target_kind in {NodeKind.EXCHANGE, NodeKind.QUEUE}),
            EdgeKind.DEAD_LETTER: source_kind == NodeKind.QUEUE and target_kind == NodeKind.EXCHANGE,
            EdgeKind.ALTERNATE_EXCHANGE: source_kind == NodeKind.EXCHANGE and target_kind == NodeKind.EXCHANGE,
            EdgeKind.SHOVEL: (
                (source_kind in {NodeKind.EXCHANGE, NodeKind.QUEUE} and target_kind == NodeKind.SHOVEL)
                or (source_kind == NodeKind.SHOVEL and target_kind in {NodeKind.EXCHANGE, NodeKind.QUEUE})
            ),
        }
        if not valid_kinds_by_edge[self.kind]:
            raise TopologyValidationError(
                f"TopologyEdge {self.kind.value!r} has invalid endpoint kinds "
                f"{source_kind.value!r} -> {target_kind.value!r}"
            )
        if self.kind != EdgeKind.SHOVEL and self.source.cluster_id != self.target.cluster_id:
            raise TopologyValidationError(
                f"TopologyEdge {self.kind.value!r} must stay within one cluster, got "
                f"{self.source.cluster_id!r} -> {self.target.cluster_id!r}"
            )
        if self.kind != EdgeKind.SHOVEL and self.source.vhost != self.target.vhost:
            raise TopologyValidationError(
                f"TopologyEdge {self.kind.value!r} must stay within one vhost, got "
                f"{self.source.vhost!r} -> {self.target.vhost!r}"
            )
        if self.kind != EdgeKind.BINDING and self.arguments is not None:
            raise TopologyValidationError("TopologyEdge.arguments is only valid for binding edges")
        if self.kind != EdgeKind.BINDING and self.arguments_captured:
            raise TopologyValidationError("TopologyEdge.arguments_captured is only valid for binding edges")
        if self.kind == EdgeKind.ALTERNATE_EXCHANGE and self.routing_key is not None:
            raise TopologyValidationError("TopologyEdge.routing_key must be None for alternate-exchange edges")
        if (
            self.kind == EdgeKind.SHOVEL
            and self.routing_key is not None
            and NodeKind.QUEUE in {source_kind, target_kind}
        ):
            raise TopologyValidationError("TopologyEdge.routing_key is invalid for shovel edges connected to queues")

    def __str__(self) -> str:
        """Return a compact representation of the directed relationship."""
        return f"{self.source} -> {self.target} [{self.kind}]"


@dataclass(frozen=True, slots=True)
class VirtualHostMetadata:
    """Captured metadata for a virtual host within one topology.

    This is not a routing node. ``default_queue_type`` describes the captured
    vhost default, independently of the types of its existing queues. ``None``
    means the default was not supplied; it does not imply ``classic``.
    """

    name: str
    default_queue_type: str | None = None

    def __post_init__(self) -> None:
        """Validate retained vhost metadata without restricting type names."""
        _require_instance(self.name, str, "VirtualHostMetadata.name")
        _require_optional_instance(self.default_queue_type, str, "VirtualHostMetadata.default_queue_type")


@dataclass(frozen=True, slots=True)
class ClusterTopology:
    """An immutable normalized graph for one captured cluster configuration.

    The graph is built from a definitions export and optional resource
    observations, and normalizes the supported topology evidence in those
    inputs. They may come from several Management API calls and need not form
    an atomic broker snapshot. The graph is not live and does not guarantee that
    messages will traverse its edges.

    ``cluster_id`` is the broker-generated ``internal_cluster_id`` and provides
    stable topology identity when present. Older or manually constructed
    exports may omit it; independently acquired topologies with
    ``cluster_id=None`` must not be merged by resource identity alone.
    ``cluster_name`` retains the broker-assigned name as evidence for later
    offline multi-cluster composition. ``cluster_label`` is presentation
    metadata and never participates in equality or hashing.

    ``vhosts`` retains declared virtual hosts, including those without queues,
    without adding routing nodes. Omitted metadata remains unknown even when
    resource identities contain a vhost name.

    ``vhost_permissions`` retains projected permission declarations and
    vhost count limits. It defaults to an inventory without captured evidence.
    ``captured_users`` retains names and management tags. It is None when
    the users section was omitted.
    ``policy_inventory`` retains declaration headers, exchange reference
    findings, and selection evidence as a narrow projection of captured data.

    ``bindings_captured`` records whether the definitions included the bindings
    section, including an explicit empty list. Hand-built graphs default to
    treating their binding edges as supplied evidence. Section and binding
    argument capture evidence participate in graph equality and hashing.
    ``queues_captured`` records queue declaration section presence for
    implicit default-exchange routes.

    ``captured_broker_versions`` retains the version evidence for concrete
    permission checks. ``exchange_internal_not_captured`` identifies nodes
    whose export omitted that flag. ``observed_exchange_attributes`` retains
    exact exchange identities, types, and internal flags from observations.
    ``supplemented_exchange_ids`` identifies exchanges added to the
    routing graph through references. Permission checks use separate
    declaration and observation evidence for those identities.
    ``observed_only_exchange_alternate_gaps`` retains the identity, policy
    gap, and argument gap for observed exchanges outside the routing graph.

    The typed node collections retain resource attributes. ``nodes``,
    ``all_node_ids``, and ``nodes_by_id`` provide cached unified graph views.
    """

    exchanges: frozenset[ExchangeNode]
    queues: frozenset[QueueNode]
    shovels: frozenset[ShovelNode]
    edges: frozenset[TopologyEdge]
    cluster_id: str | None = None
    cluster_name: str | None = None
    cluster_label: str | None = field(default=None, compare=False, hash=False)
    vhosts: frozenset[VirtualHostMetadata] = frozenset()
    vhost_permissions: VhostPermissionsInventory = field(default_factory=VhostPermissionsInventory)
    policy_inventory: PolicyInventory = field(default_factory=PolicyInventory)
    captured_users: tuple[CapturedUser, ...] | None = None
    bindings_captured: bool = True
    captured_broker_versions: tuple[str, ...] = ()
    exchange_internal_not_captured: frozenset[NodeId] = frozenset()
    observed_exchange_attributes: frozenset[tuple[NodeId, str, bool]] = frozenset()
    supplemented_exchange_ids: frozenset[NodeId] = frozenset()
    queues_captured: bool = True
    observed_only_exchange_alternate_gaps: frozenset[tuple[NodeId, bool, bool]] = frozenset()
    _bindings_without_captured_arguments: frozenset[TopologyEdge] = field(init=False, repr=False)
    _nodes: frozenset[TopologyNode] = field(init=False, repr=False, compare=False, hash=False)
    _all_node_ids: frozenset[NodeId] = field(init=False, repr=False, compare=False, hash=False)
    _nodes_by_id: Mapping[NodeId, TopologyNode] = field(init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        """Validate graph consistency and construct immutable lookup views."""
        _require_optional_instance(self.cluster_id, str, "ClusterTopology.cluster_id")
        _require_optional_instance(self.cluster_name, str, "ClusterTopology.cluster_name")
        _require_optional_instance(self.cluster_label, str, "ClusterTopology.cluster_label")
        _require_instance(self.vhost_permissions, VhostPermissionsInventory, "ClusterTopology.vhost_permissions")
        _require_instance(self.policy_inventory, PolicyInventory, "ClusterTopology.policy_inventory")
        _require_instance(self.bindings_captured, bool, "ClusterTopology.bindings_captured")
        _require_instance(self.queues_captured, bool, "ClusterTopology.queues_captured")
        if self.captured_users is not None:
            if not isinstance(self.captured_users, tuple) or any(
                not isinstance(user, CapturedUser) for user in self.captured_users
            ):
                raise TopologyValidationError("ClusterTopology.captured_users must be a tuple of CapturedUser or None")
            object.__setattr__(self, "captured_users", tuple(sorted(self.captured_users)))
        if (
            any(row.declaration.id.cluster_id != self.cluster_id for row in self.policy_inventory.policies)
            or any(row.resource.cluster_id != self.cluster_id for row in self.policy_inventory.selections)
            or any(row.policy.cluster_id != self.cluster_id for row in self.policy_inventory.exchange_references)
        ):
            raise TopologyValidationError("policy inventory evidence must belong to the topology cluster")
        collections = (
            ("ClusterTopology.exchanges", self.exchanges, ExchangeNode),
            ("ClusterTopology.queues", self.queues, QueueNode),
            ("ClusterTopology.shovels", self.shovels, ShovelNode),
            ("ClusterTopology.edges", self.edges, TopologyEdge),
            ("ClusterTopology.vhosts", self.vhosts, VirtualHostMetadata),
        )
        for field_name, values, value_type in collections:
            if not isinstance(values, frozenset):
                raise TopologyValidationError(f"{field_name} must be a frozenset, got {values!r}")
            for value in values:
                _require_instance(value, value_type, field_name)

        if len({vhost.name for vhost in self.vhosts}) != len(self.vhosts):
            raise TopologyValidationError("conflicting virtual host metadata for the same name")
        self._validate_permission_evidence()

        seen: dict[NodeId, ExchangeNode | QueueNode | ShovelNode] = {}
        all_nodes: tuple[TopologyNode, ...] = (*self.exchanges, *self.queues, *self.shovels)
        for node in all_nodes:
            if node.id.cluster_id != self.cluster_id:
                raise TopologyValidationError(
                    f"node {node.id} belongs to cluster {node.id.cluster_id!r}, "
                    f"not topology cluster {self.cluster_id!r}"
                )
            prior = seen.get(node.id)
            if prior is not None and prior != node:
                raise TopologyValidationError(f"conflicting node data for {node.id}: {prior!r} vs {node!r}")
            seen[node.id] = node

        for edge in self.edges:
            if edge.source.cluster_id != self.cluster_id or edge.target.cluster_id != self.cluster_id:
                raise TopologyValidationError(
                    f"edge {edge} contains a node outside topology cluster {self.cluster_id!r}"
                )

        nodes = frozenset(all_nodes)
        object.__setattr__(
            self,
            "_bindings_without_captured_arguments",
            frozenset(edge for edge in self.edges if edge.kind == EdgeKind.BINDING and not edge.arguments_captured),
        )
        object.__setattr__(self, "_nodes", nodes)
        object.__setattr__(self, "_all_node_ids", frozenset(seen))
        object.__setattr__(self, "_nodes_by_id", MappingProxyType(dict(seen)))

    def _validate_permission_evidence(self) -> None:
        versions = self.captured_broker_versions
        if not isinstance(versions, tuple) or any(not isinstance(version, str) or not version for version in versions):
            raise TopologyValidationError("ClusterTopology.captured_broker_versions must contain nonempty strings")
        object.__setattr__(self, "captured_broker_versions", tuple(sorted(set(versions))))
        if not isinstance(self.supplemented_exchange_ids, frozenset) or any(
            not isinstance(identity, NodeId)
            or identity.kind != NodeKind.EXCHANGE
            or identity.cluster_id != self.cluster_id
            for identity in self.supplemented_exchange_ids
        ):
            raise TopologyValidationError("Supplemented exchange IDs must identify exchanges in the topology cluster")
        if not isinstance(self.exchange_internal_not_captured, frozenset) or (
            self.exchange_internal_not_captured
            and not self.exchange_internal_not_captured <= {exchange.id for exchange in self.exchanges}
        ):
            raise TopologyValidationError("Missing exchange internal flags must refer to contained exchanges")
        if not isinstance(self.observed_exchange_attributes, frozenset):
            raise TopologyValidationError("Observed exchange attributes must be a frozenset")
        for observation in self.observed_exchange_attributes:
            if not isinstance(observation, tuple):
                raise TopologyValidationError("Observed exchange attributes must be tuples")
            match observation:
                case (NodeId(kind=NodeKind.EXCHANGE, cluster_id=cluster_id), str(), bool()) if (
                    cluster_id == self.cluster_id
                ):
                    continue
            raise TopologyValidationError("Observed exchange attributes require an exchange identity, type, and flag")
        self._validate_observed_exchange_alternate_gaps()

    def _validate_observed_exchange_alternate_gaps(self) -> None:
        rows = self.observed_only_exchange_alternate_gaps
        if not isinstance(rows, frozenset):
            raise TopologyValidationError("Observed exchange alternate gaps must be a frozenset")
        if not rows:
            return
        observed = {identity for identity, _, _ in self.observed_exchange_attributes}
        seen: set[NodeId] = set()
        for row in rows:
            match row:
                case (NodeId() as identity, bool(), bool()) if identity in observed and identity not in seen:
                    seen.add(identity)
                case _:
                    raise TopologyValidationError("Alternate gaps require two flags for a distinct observed exchange")

    def __reduce__(
        self,
    ) -> tuple[
        type[ClusterTopology],
        tuple[
            frozenset[ExchangeNode],
            frozenset[QueueNode],
            frozenset[ShovelNode],
            frozenset[TopologyEdge],
            str | None,
            str | None,
            str | None,
            frozenset[VirtualHostMetadata],
            VhostPermissionsInventory,
            PolicyInventory,
            tuple[CapturedUser, ...] | None,
            bool,
            tuple[str, ...],
            frozenset[NodeId],
            frozenset[tuple[NodeId, str, bool]],
            frozenset[NodeId],
            bool,
            frozenset[tuple[NodeId, bool, bool]],
        ],
    ]:
        """Serialize canonical graph data and rebuild derived caches on load."""
        return (
            type(self),
            (
                self.exchanges,
                self.queues,
                self.shovels,
                self.edges,
                self.cluster_id,
                self.cluster_name,
                self.cluster_label,
                self.vhosts,
                self.vhost_permissions,
                self.policy_inventory,
                self.captured_users,
                self.bindings_captured,
                self.captured_broker_versions,
                self.exchange_internal_not_captured,
                self.observed_exchange_attributes,
                self.supplemented_exchange_ids,
                self.queues_captured,
                self.observed_only_exchange_alternate_gaps,
            ),
        )

    @property
    def all_node_ids(self) -> frozenset[NodeId]:
        """Return the precomputed identities of every contained graph node."""
        return self._all_node_ids

    @property
    def nodes(self) -> frozenset[TopologyNode]:
        """Return every resource node contained in this immutable graph."""
        return self._nodes

    @property
    def nodes_by_id(self) -> Mapping[NodeId, TopologyNode]:
        """Precomputed immutable mapping with O(1) node lookup."""
        return self._nodes_by_id

    def dangling_edges(self) -> frozenset[TopologyEdge]:
        """Return edges whose source or target is not contained in the graph.

        RabbitMQ definitions can reference resources absent from the captured
        topology. This method reports that structural fact without inferring
        whether the resource exists elsewhere or will be declared later.
        """
        known = self.all_node_ids
        return frozenset(e for e in self.edges if e.source not in known or e.target not in known)
