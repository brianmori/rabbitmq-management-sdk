"""Explain a bounded subset of internal-backend AMQP 0-9-1 permission checks."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from rabbitmq_management_sdk._capture_text import _is_opaque_capture_text
from rabbitmq_management_sdk.exceptions import TopologyAnalysisError, TopologyValidationError
from rabbitmq_management_sdk.topology.models import ExchangeNode, NodeId, NodeKind
from rabbitmq_management_sdk.topology.permission_exposure import CapturedPermissionId
from rabbitmq_management_sdk.topology.vhost_permissions import VhostPermission, VhostTopicPermission

if TYPE_CHECKING:
    from rabbitmq_management_sdk.topology.models import ClusterTopology
    from rabbitmq_management_sdk.topology.principal_permissions import PrincipalPermissionsInventory

type _Operation = Literal["basic.publish", "basic.consume", "queue.bind"]
type _Grant = VhostPermission | VhostTopicPermission
type _GrantKey = tuple[str, str, str | None]
type _Field = Literal["read", "write"]

_MAX_QUESTIONS = 100
_MAX_PATTERN_LENGTH = 512
_MAX_SHORTSTR_LENGTH = 255
# Stable releases within the broker-verified ranges in the permission guide.
_SUPPORTED_VERSION = re.compile(r"4\.(?:[23]\.[0-9]|4\.[0-2])")
_EXCHANGE_TYPES = {"direct", "fanout", "headers", "topic"}
_REPLY_TO = "amq.rabbitmq.reply-to"
_REGEX_SYNTAX = frozenset(r".^$*+?{}[]\|()")
_REDACTED_PATTERN = "[redacted]"


class PermissionOperationStatus(StrEnum):
    """Conjunction of the modeled permission checks for one example."""

    PASS = "pass"
    FAIL = "fail"
    UNDETERMINED = "undetermined"


class PermissionCheckStatus(StrEnum):
    """Result of one required ordinary or potential topic permission check."""

    MATCH = "match"
    NO_MATCH = "no_match"
    NO_ORDINARY_GRANT = "no_ordinary_grant"
    NO_ADDITIONAL_TOPIC_GRANT = "no_additional_topic_grant"
    UNDETERMINED = "undetermined"


class PermissionOperationApplicability(StrEnum):
    """Whether the resource declarations support the modeled command shape."""

    APPLICABLE = "applicable"
    INAPPLICABLE = "inapplicable"
    UNDETERMINED = "undetermined"


class PermissionOperationGap(StrEnum):
    """A missing prerequisite, unsupported input, or ambiguity."""

    UNSUPPORTED_PROTOCOL = "unsupported_protocol"
    UNSUPPORTED_BACKEND = "unsupported_backend"
    BROKER_VERSION_NOT_CAPTURED = "broker_version_not_captured"
    CONFLICTING_BROKER_VERSIONS = "conflicting_broker_versions"
    UNSUPPORTED_BROKER_VERSION = "unsupported_broker_version"
    OUTSIDE_VHOST_SCOPE = "outside_vhost_scope"
    VHOST_NOT_CAPTURED = "vhost_not_captured"
    RESOURCE_NOT_CAPTURED = "resource_not_captured"
    EXCHANGE_INTERNAL_NOT_CAPTURED = "exchange_internal_not_captured"
    CONFLICTING_EXCHANGE_TYPES = "conflicting_exchange_types"
    CONFLICTING_EXCHANGE_INTERNAL_FLAGS = "conflicting_exchange_internal_flags"
    UNSUPPORTED_EXCHANGE_TYPE = "unsupported_exchange_type"
    UNSUPPORTED_RESOURCE_NAME = "unsupported_resource_name"
    UNSUPPORTED_QUEUE_CONTEXT = "unsupported_queue_context"
    INTERNAL_EXCHANGE = "internal_exchange"
    DEFAULT_EXCHANGE_BIND = "default_exchange_bind"
    KEY_NOT_SUPPLIED = "key_not_supplied"
    UNSUPPORTED_KEY = "unsupported_key"
    PERMISSIONS_NOT_CAPTURED = "permissions_not_captured"
    TOPIC_PERMISSIONS_NOT_CAPTURED = "topic_permissions_not_captured"
    CONFLICTING_GRANTS = "conflicting_grants"
    UNSUPPORTED_PATTERN = "unsupported_pattern"
    OPAQUE_PATTERN = "opaque_pattern"


@dataclass(frozen=True, slots=True)
class PermissionOperationQuestion:
    """An exact command example with an optional key (None means unavailable)."""

    principal: str
    vhost: str
    operation: _Operation
    exchange: str | None = None
    queue: str | None = None
    routing_key: str | None = None

    def __post_init__(self) -> None:
        """Validate the command shape without interpreting any names."""
        if not isinstance(self.principal, str) or not isinstance(self.vhost, str):
            raise TopologyValidationError("Permission operation principal and vhost must be strings")
        if self.operation not in ("basic.publish", "basic.consume", "queue.bind"):
            raise TopologyValidationError("Unknown permission operation")
        needs_exchange = self.operation != "basic.consume"
        needs_queue = self.operation != "basic.publish"
        if needs_exchange != isinstance(self.exchange, str) or (not needs_exchange and self.exchange is not None):
            raise TopologyValidationError("Permission operation exchange must agree with the command")
        if (needs_queue and not isinstance(self.queue, str)) or (not needs_queue and self.queue is not None):
            raise TopologyValidationError("Permission operation queue must agree with the command")
        if self.routing_key is not None and (not needs_exchange or not isinstance(self.routing_key, str)):
            raise TopologyValidationError("Permission operation routing key must agree with the command")


@dataclass(frozen=True, slots=True)
class PermissionOperationBatch:
    """Questions and explicit assumptions about protocol and authorization.

    Supplying a batch asserts completeness of present sections within the
    capture's declared, in-scope vhosts. Each exact principal is assumed
    authenticated on a channel. Publish examples supply one effective key.
    """

    protocol: str
    authorization_backend: str
    questions: tuple[PermissionOperationQuestion, ...]

    def __post_init__(self) -> None:
        """Validate the finite ordered question collection and assumptions."""
        if not isinstance(self.protocol, str) or not isinstance(self.authorization_backend, str):
            raise TopologyValidationError("Permission operation protocol and backend must be strings")
        if (
            not isinstance(self.questions, tuple)
            or len(self.questions) > _MAX_QUESTIONS
            or any(not isinstance(question, PermissionOperationQuestion) for question in self.questions)
        ):
            raise TopologyValidationError("Permission operation questions must be a tuple of at most 100 questions")


@dataclass(frozen=True, slots=True)
class PermissionOperationResource:
    """Exact resource identity and known declaration attributes.

    A false captured flag leaves existence unknown. Default exchange
    existence follows from the declared vhost.
    """

    identity: NodeId
    captured: bool
    exchange_type: str | None = None
    internal: bool | None = None
    gaps: tuple[PermissionOperationGap, ...] = ()


@dataclass(frozen=True, slots=True)
class PermissionOperationCheck:
    """One check, including its original pattern and competing declarations."""

    source: CapturedPermissionId
    resource: NodeId
    field: _Field
    subject: str | None
    status: PermissionCheckStatus
    candidates: tuple[_Grant, ...] | None
    gaps: tuple[PermissionOperationGap, ...] = ()

    @property
    def pattern(self) -> str | None:
        """Return the original pattern when a single candidate was available."""
        if self.candidates is None or len(self.candidates) != 1:
            return None
        declaration = self.candidates[0]
        return declaration.read_pattern if self.field == "read" else declaration.write_pattern


@dataclass(frozen=True, slots=True)
class PermissionOperationResult:
    """One offline answer with separate command applicability and check evidence."""

    question: PermissionOperationQuestion
    protocol: str
    authorization_backend: str
    broker_versions: tuple[str, ...]
    status: PermissionOperationStatus
    applicability: PermissionOperationApplicability
    resources: tuple[PermissionOperationResource, ...]
    checks: tuple[PermissionOperationCheck, ...]
    gaps: tuple[PermissionOperationGap, ...]


@dataclass(frozen=True, slots=True)
class PermissionOperationComparison:
    """Before and after explanations for the same question in one cluster."""

    before: PermissionOperationResult
    after: PermissionOperationResult

    @property
    def changed(self) -> bool | None:
        """Return whether two determined permission outcomes differ."""
        if PermissionOperationStatus.UNDETERMINED in (self.before.status, self.after.status):
            return None
        return self.before.status != self.after.status


def validate_permission_batch(batch: PermissionOperationBatch) -> None:
    """Validate the batch at the facade boundary."""
    if not isinstance(batch, PermissionOperationBatch):
        raise TopologyAnalysisError("permission_operations must be a PermissionOperationBatch")


def _supported_subject(value: str) -> bool:
    return len(value) <= _MAX_SHORTSTR_LENGTH and value.isascii() and value.isprintable()


def _resource_name_context_gap(name: str) -> PermissionOperationGap | None:
    # The command must carry the exact name as an AMQP short string.
    if len(name) > _MAX_SHORTSTR_LENGTH or not name.isprintable() or len(name.encode("utf-8")) > _MAX_SHORTSTR_LENGTH:
        return PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME
    return None


def _anchored_literal(pattern: str) -> str | None:
    if (
        len(pattern) > _MAX_PATTERN_LENGTH
        or not pattern.isascii()
        or not pattern.isprintable()
        or not (pattern.startswith("^") and pattern.endswith("$"))
    ):
        return None
    body = pattern[1:-1]
    if not _REGEX_SYNTAX.isdisjoint(body.replace(r"\.", "")):
        return None
    return body.replace(r"\.", ".")


def _matches(pattern: str, subject: str) -> bool | None:
    """Parse only the supported literals and compare without a regex engine."""
    if pattern == ".*":
        return True
    literal = "" if pattern == "" else _anchored_literal(pattern)
    return None if literal is None else literal == subject


def _safe_text(value: str) -> str:
    return "[redacted]" if _is_opaque_capture_text(value) else value


def _safe_pattern(pattern: str) -> str:
    literal = _anchored_literal(pattern)
    if literal is None and pattern.startswith("^"):
        # Detect a leading credential marker in unsupported anchored text too.
        literal = pattern[1:].removesuffix("$")
    if _is_opaque_capture_text(pattern) or _is_opaque_capture_text(literal):
        return _REDACTED_PATTERN
    return pattern


def _safe_grant(grant: _Grant) -> _Grant:
    write, read = _safe_pattern(grant.write_pattern), _safe_pattern(grant.read_pattern)
    if isinstance(grant, VhostPermission):
        return replace(
            grant, write_pattern=write, read_pattern=read, configure_pattern=_safe_pattern(grant.configure_pattern)
        )
    return replace(grant, write_pattern=write, read_pattern=read)


def _grant_index(
    inventory: PrincipalPermissionsInventory, questions: tuple[PermissionOperationQuestion, ...]
) -> dict[_GrantKey, tuple[_Grant, ...]]:
    requested: set[_GrantKey] = {(q.principal, q.vhost, None) for q in questions}
    requested.update((q.principal, q.vhost, q.exchange) for q in questions if q.exchange is not None)
    grants: dict[_GrantKey, list[_Grant]] = defaultdict(list)
    for name in {question.principal for question in questions}:
        principal = inventory.by_principal.get(name)
        if principal is None:
            continue
        for vhost, grant in principal.permissions or ():
            if (name, vhost, None) in requested:
                grants[name, vhost, None].append(grant)
        for vhost, topic in principal.topic_permissions or ():
            if (name, vhost, topic.exchange) in requested:
                grants[name, vhost, topic.exchange].append(topic)
    return {identity: tuple(_safe_grant(grant) for grant in dict.fromkeys(rows)) for identity, rows in grants.items()}


def _check(
    source: CapturedPermissionId,
    resource: NodeId,
    field: _Field,
    subject: str | None,
    candidates: tuple[_Grant, ...] | None,
    gaps: list[PermissionOperationGap],
) -> PermissionOperationCheck:
    topic = source.exchange is not None
    status = PermissionCheckStatus.UNDETERMINED
    patterns = tuple(grant.read_pattern if field == "read" else grant.write_pattern for grant in candidates or ())
    opaque = _REDACTED_PATTERN in patterns
    if opaque:
        gaps.append(PermissionOperationGap.OPAQUE_PATTERN)
    if candidates is None:
        gaps.append(
            PermissionOperationGap.TOPIC_PERMISSIONS_NOT_CAPTURED
            if topic
            else PermissionOperationGap.PERMISSIONS_NOT_CAPTURED
        )
    elif len(candidates) > 1:
        gaps.append(PermissionOperationGap.CONFLICTING_GRANTS)
    elif candidates:
        if not opaque and subject is not None and _supported_subject(subject):
            match = _matches(patterns[0], subject)
            if match is None:
                gaps.append(PermissionOperationGap.UNSUPPORTED_PATTERN)
            elif not gaps:
                status = PermissionCheckStatus.MATCH if match else PermissionCheckStatus.NO_MATCH
    elif not gaps:
        status = PermissionCheckStatus.NO_ADDITIONAL_TOPIC_GRANT if topic else PermissionCheckStatus.NO_ORDINARY_GRANT
    return PermissionOperationCheck(source, resource, field, subject, status, candidates, tuple(sorted(set(gaps))))


def _version_gap(versions: tuple[str, ...]) -> PermissionOperationGap | None:
    if not versions:
        return PermissionOperationGap.BROKER_VERSION_NOT_CAPTURED
    if len(versions) != 1:
        return PermissionOperationGap.CONFLICTING_BROKER_VERSIONS
    if _SUPPORTED_VERSION.fullmatch(versions[0]) is None:
        return PermissionOperationGap.UNSUPPORTED_BROKER_VERSION
    return None


def _queue_context_gap(name: str) -> PermissionOperationGap | None:
    if name in ("", _REPLY_TO) or name.startswith(_REPLY_TO + "."):
        return PermissionOperationGap.UNSUPPORTED_QUEUE_CONTEXT
    return _resource_name_context_gap(name)


def _exchange_type_gap(resource: PermissionOperationResource) -> PermissionOperationGap | None:
    if not resource.captured:
        return PermissionOperationGap.RESOURCE_NOT_CAPTURED
    if PermissionOperationGap.CONFLICTING_EXCHANGE_TYPES in resource.gaps:
        return PermissionOperationGap.CONFLICTING_EXCHANGE_TYPES
    if resource.exchange_type not in _EXCHANGE_TYPES:
        return PermissionOperationGap.UNSUPPORTED_EXCHANGE_TYPE
    return None


def _publish_internal_gap(resource: PermissionOperationResource) -> PermissionOperationGap | None:
    if not resource.captured or resource.internal is not None:
        return None
    conflict = PermissionOperationGap.CONFLICTING_EXCHANGE_INTERNAL_FLAGS
    return conflict if conflict in resource.gaps else PermissionOperationGap.EXCHANGE_INTERNAL_NOT_CAPTURED


@dataclass(slots=True)
class _Evaluation:
    topology: ClusterTopology
    batch: PermissionOperationBatch
    inventory: PrincipalPermissionsInventory
    grants: dict[_GrantKey, tuple[_Grant, ...]]
    cluster_id: str | None
    declared_vhosts: frozenset[str]
    scope: frozenset[str] | None
    observations: dict[NodeId, set[tuple[str, bool]]]

    def _exchange_resource(self, identity: NodeId) -> PermissionOperationResource:
        raw_id = replace(identity, cluster_id=self.topology.cluster_id)
        observed = self.observations.get(raw_id, set())
        types = {exchange_type for exchange_type, _ in observed}
        internal = {value for _, value in observed}
        node = self.topology.nodes_by_id.get(raw_id)
        if isinstance(node, ExchangeNode) and raw_id not in self.topology.supplemented_exchange_ids:
            types.add(node.exchange_type)
            if raw_id not in self.topology.exchange_internal_not_captured:
                internal.add(node.internal)
        if identity.name == "" and identity.vhost in self.declared_vhosts:
            types.add("direct")
            internal.add(False)
        gaps = []
        if len(types) > 1:
            gaps.append(PermissionOperationGap.CONFLICTING_EXCHANGE_TYPES)
        if len(internal) > 1:
            gaps.append(PermissionOperationGap.CONFLICTING_EXCHANGE_INTERNAL_FLAGS)
        return PermissionOperationResource(
            identity,
            bool(types),
            types.pop() if len(types) == 1 else None,
            internal.pop() if len(internal) == 1 else None,
            tuple(sorted(gaps)),
        )

    def _prerequisites(self, vhost: str) -> list[PermissionOperationGap]:
        gaps: list[PermissionOperationGap] = []
        if self.batch.protocol != "amqp091":
            gaps.append(PermissionOperationGap.UNSUPPORTED_PROTOCOL)
        if version_gap := _version_gap(self.topology.captured_broker_versions):
            gaps.append(version_gap)
        if self.scope is not None and vhost not in self.scope:
            gaps.append(PermissionOperationGap.OUTSIDE_VHOST_SCOPE)
        if vhost not in self.declared_vhosts:
            gaps.append(PermissionOperationGap.VHOST_NOT_CAPTURED)
        return gaps

    def explain(self, question: PermissionOperationQuestion) -> PermissionOperationResult:
        ordinary = CapturedPermissionId(self.cluster_id, question.vhost, question.principal)
        context_gaps = self._prerequisites(question.vhost)
        check_gaps = list(context_gaps)
        if self.batch.authorization_backend != "rabbit_auth_backend_internal":
            check_gaps.append(PermissionOperationGap.UNSUPPORTED_BACKEND)
        if PermissionOperationGap.OUTSIDE_VHOST_SCOPE in context_gaps:
            return self._result(question, PermissionOperationApplicability.UNDETERMINED, (), (), check_gaps)

        ordinary_grants = (
            self.grants.get((question.principal, question.vhost, None), ())
            if self.inventory.permissions_captured
            else None
        )
        resources = []
        checks = []
        applicability_gaps = list(context_gaps)
        queue_gap = None
        if question.queue is not None:
            queue_id = NodeId(question.vhost, question.queue, NodeKind.QUEUE, self.cluster_id)
            queue = PermissionOperationResource(
                queue_id, replace(queue_id, cluster_id=self.topology.cluster_id) in self.topology.all_node_ids
            )
            resources.append(queue)
            queue_gap = _queue_context_gap(question.queue)
            if queue_gap is not None:
                applicability_gaps.append(queue_gap)
            elif not queue.captured:
                applicability_gaps.append(PermissionOperationGap.RESOURCE_NOT_CAPTURED)
            if queue_gap != PermissionOperationGap.UNSUPPORTED_QUEUE_CONTEXT:
                name_gaps = (
                    [] if _supported_subject(question.queue) else [PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME]
                )
                checks.append(
                    _check(
                        ordinary,
                        queue_id,
                        "read" if question.operation == "basic.consume" else "write",
                        question.queue,
                        ordinary_grants,
                        check_gaps + name_gaps,
                    )
                )

        command_block = None
        if question.exchange is not None:
            exchange_id = NodeId(question.vhost, question.exchange, NodeKind.EXCHANGE, self.cluster_id)
            exchange = self._exchange_resource(exchange_id)
            resources.append(exchange)
            if queue_gap is None:
                exchange_checks, exchange_gaps, command_block = self._exchange_checks(
                    question,
                    ordinary,
                    exchange,
                    ordinary_grants,
                    check_gaps,
                )
                checks.extend(exchange_checks)
                applicability_gaps.extend(exchange_gaps)

        if command_block is not None and not context_gaps:
            applicability = PermissionOperationApplicability.INAPPLICABLE
        elif applicability_gaps:
            applicability = PermissionOperationApplicability.UNDETERMINED
        else:
            applicability = PermissionOperationApplicability.APPLICABLE
        return self._result(question, applicability, tuple(resources), tuple(checks), applicability_gaps + check_gaps)

    def _result(
        self,
        question: PermissionOperationQuestion,
        applicability: PermissionOperationApplicability,
        resources: tuple[PermissionOperationResource, ...],
        checks: tuple[PermissionOperationCheck, ...],
        operation_gaps: list[PermissionOperationGap],
    ) -> PermissionOperationResult:
        gaps = set(operation_gaps).union(*(check.gaps for check in checks))
        status = PermissionOperationStatus.UNDETERMINED
        failed = {PermissionCheckStatus.NO_MATCH, PermissionCheckStatus.NO_ORDINARY_GRANT}
        if any(check.status in failed for check in checks):
            status = PermissionOperationStatus.FAIL
        elif not gaps:
            status = PermissionOperationStatus.PASS
        return PermissionOperationResult(
            question,
            self.batch.protocol,
            self.batch.authorization_backend,
            tuple(_safe_text(version) for version in self.topology.captured_broker_versions),
            status,
            applicability,
            resources,
            checks,
            tuple(sorted(gaps)),
        )

    def _exchange_checks(
        self,
        question: PermissionOperationQuestion,
        ordinary: CapturedPermissionId,
        exchange: PermissionOperationResource,
        ordinary_grants: tuple[_Grant, ...] | None,
        check_gaps: list[PermissionOperationGap],
    ) -> tuple[list[PermissionOperationCheck], list[PermissionOperationGap], PermissionOperationGap | None]:
        name = exchange.identity.name
        if question.operation == "queue.bind" and name == "":
            block = PermissionOperationGap.DEFAULT_EXCHANGE_BIND
            return [], [block], block

        field: _Field = "write" if question.operation == "basic.publish" else "read"
        name_gaps = [] if _supported_subject(name) else [PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME]
        name_context_gap = _resource_name_context_gap(name)
        type_gap = _exchange_type_gap(exchange)
        internal_gap = _publish_internal_gap(exchange) if question.operation == "basic.publish" else None
        key_gap = _routing_key_gap(question.routing_key)
        topic_context_gaps = [gap for gap in (name_context_gap, type_gap, internal_gap) if gap is not None]
        applicability_gaps = topic_context_gaps + ([key_gap] if key_gap is not None else [])
        checks = [
            _check(ordinary, exchange.identity, field, name or "amq.default", ordinary_grants, check_gaps + name_gaps)
        ]
        if question.operation == "basic.publish" and exchange.internal is True:
            block = PermissionOperationGap.INTERNAL_EXCHANGE
            return checks, [*applicability_gaps, block], block
        if type_gap is None and exchange.exchange_type != "topic":
            return checks, applicability_gaps, None

        source = replace(ordinary, exchange=name)
        candidates = (
            self.grants.get((question.principal, question.vhost, name), ())
            if self.inventory.topic_permissions_captured
            else None
        )
        topic_gaps = check_gaps + topic_context_gaps
        # A known absent topic grant has no pattern to match against the key.
        if key_gap is not None and candidates != ():
            topic_gaps.append(key_gap)
        checks.append(_check(source, exchange.identity, field, question.routing_key, candidates, topic_gaps))
        return checks, applicability_gaps, None


def _routing_key_gap(key: str | None) -> PermissionOperationGap | None:
    if key is None:
        return PermissionOperationGap.KEY_NOT_SUPPLIED
    if not _supported_subject(key):
        return PermissionOperationGap.UNSUPPORTED_KEY
    return None


def explain_permission_operations(
    topology: ClusterTopology,
    inventory: PrincipalPermissionsInventory,
    batch: PermissionOperationBatch,
    *,
    cluster_id: str | None,
    vhosts: frozenset[str] | None,
) -> tuple[PermissionOperationResult, ...]:
    """Evaluate examples in caller order using only retained offline evidence."""
    scoped_questions = tuple(question for question in batch.questions if vhosts is None or question.vhost in vhosts)
    exchange_ids = {
        NodeId(question.vhost, question.exchange, NodeKind.EXCHANGE, topology.cluster_id)
        for question in scoped_questions
        if question.exchange is not None
    }
    observations: dict[NodeId, set[tuple[str, bool]]] = defaultdict(set)
    for identity, exchange_type, internal in topology.observed_exchange_attributes:
        if identity in exchange_ids:
            observations[identity].add((exchange_type, internal))
    evaluation = _Evaluation(
        topology,
        batch,
        inventory,
        _grant_index(inventory, scoped_questions),
        cluster_id,
        frozenset(vhost.name for vhost in topology.vhosts),
        vhosts,
        observations,
    )
    return tuple(evaluation.explain(question) for question in batch.questions)
