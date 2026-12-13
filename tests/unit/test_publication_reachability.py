"""Opt-in publication destinations and evidence-aware comparisons."""

from __future__ import annotations

import pickle
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from tests.shared.parser_fixtures import _binding, _exchange, _observed_queue, _policy, _queue, _response, _vhost

from rabbitmq_management_sdk import ClusterAuditor, TopologyAnalysisError, compare_captures
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
from rabbitmq_management_sdk.topology import (
    NodeId,
    NodeKind,
    PermissionOperationApplicability,
    PermissionOperationBatch,
    PermissionOperationGap,
    PermissionOperationQuestion,
    PermissionOperationStatus,
    PublicationQueueChange,
    PublicationQueueStatus,
    RoutingUncertainty,
)
from rabbitmq_management_sdk.topology.routing import _ExchangeRouter

if TYPE_CHECKING:
    from rabbitmq_management_sdk.topology.routing import _RoutingEvidence

pytestmark = pytest.mark.unit
_VHOST = "/orders"
_KEY = "order.created"
_QUESTION = PermissionOperationQuestion("publisher", _VHOST, "basic.publish", "events", routing_key=_KEY)
_BATCH = PermissionOperationBatch("amqp091", "rabbit_auth_backend_internal", (_QUESTION,))
_ORDER_BINDING = _binding("events", "orders", _KEY, vhost=_VHOST)
_ARCHIVE_BINDING = _binding("events", "archive", _KEY, vhost=_VHOST)


def _capture(
    *, omit: tuple[str, ...] = (), observations: tuple[ExchangeResponse, ...] | None = None, **changes: object
) -> ClusterAuditor:
    fields: dict[str, object] = {
        "rabbitmq_version": "4.3.8",
        "vhosts": [_vhost(_VHOST), _vhost("/elsewhere")],
        "queues": [_queue("orders", _VHOST), _queue("archive", _VHOST), _queue("orders", "/elsewhere")],
        "exchanges": [_exchange("events", _VHOST, "topic")],
        "bindings": [_ORDER_BINDING],
        "permissions": [{"user": "publisher", "vhost": _VHOST, "write": ".*", "read": "", "configure": ""}],
    }
    fields.update(changes)
    response = _response(**fields)
    return ClusterAuditor(
        ClusterDefinitionsResponse.model_validate(
            response.model_dump(by_alias=True, exclude_unset=True, exclude=set(omit))
        ),
        queues=() if observations is not None else None,
        exchanges=observations,
    )


def _queue_id(name: str, cluster_id: str | None = None) -> NodeId:
    return NodeId(_VHOST, name, NodeKind.QUEUE, cluster_id)


def test_route_only_gain_and_reverse_loss_keep_grants_unchanged() -> None:
    before, after = _capture(), _capture(bindings=[_ORDER_BINDING, _ARCHIVE_BINDING])
    forward = before.compare(after, cluster_id="mapped", publication_reachability=_BATCH)
    assert forward == compare_captures(before, after, cluster_id="mapped", publication_reachability=_BATCH)
    for grants in (forward.permissions, forward.topic_permissions):
        assert not (grants.added or grants.removed or grants.changed or grants.ambiguous)
    (result,) = forward.publication_reachability
    archive, orders = _queue_id("archive", "mapped"), _queue_id("orders", "mapped")
    assert result.before.permission == result.after.permission
    assert result.before.reachable_queues == (orders,)
    assert result.after.reachable_queues == (archive, orders)
    assert result.gained == (archive,)
    assert not result.lost and not result.undetermined
    assert result.queues[0] == PublicationQueueChange(
        archive, PublicationQueueStatus.UNREACHABLE, PublicationQueueStatus.REACHABLE
    )
    assert result.after.origin.cluster_id == "mapped"
    (reverse,) = after.compare(before, cluster_id="mapped", publication_reachability=_BATCH).publication_reachability
    assert reverse.lost == (archive,) and reverse.gained == ()


def test_omitted_bindings_and_scope_do_not_establish_an_earlier_negative() -> None:
    before = _capture(omit=("bindings",))
    after = _capture(bindings=[_ARCHIVE_BINDING])
    (unknown,) = before.compare(after, cluster_id="mapped", publication_reachability=_BATCH).publication_reachability
    archive = _queue_id("archive", "mapped")
    assert unknown.before.open_branch
    assert unknown.before.issues[0].reason == RoutingUncertainty.BINDINGS_NOT_CAPTURED
    assert unknown.gained == ()
    assert unknown.undetermined == (
        PublicationQueueChange(archive, PublicationQueueStatus.UNDETERMINED, PublicationQueueStatus.REACHABLE),
    )
    empty = _capture(bindings=[])
    (known,) = empty.compare(after, cluster_id="mapped", publication_reachability=_BATCH).publication_reachability
    assert not known.before.open_branch
    assert known.gained == (archive,)
    (scoped,) = empty.compare(
        after, cluster_id="mapped", before_vhosts=["/elsewhere"], publication_reachability=_BATCH
    ).publication_reachability
    assert scoped.before.permission.gaps == (PermissionOperationGap.OUTSIDE_VHOST_SCOPE,)
    assert scoped.gained == () and scoped.undetermined == unknown.undetermined
    assert scoped.after == unknown.after


def test_grant_changes_preserve_structural_destinations() -> None:
    denied = _capture(
        topic_permissions=[
            {"user": "publisher", "vhost": _VHOST, "exchange": "events", "write": "^elsewhere$", "read": ""}
        ]
    )
    allowed = _capture()
    unknown = _capture(omit=("topic_permissions",))
    for before, status, gained in (
        (denied, PermissionOperationStatus.FAIL, (_queue_id("orders", "mapped"),)),
        (unknown, PermissionOperationStatus.UNDETERMINED, ()),
    ):
        (result,) = before.compare(
            allowed, cluster_id="mapped", publication_reachability=_BATCH
        ).publication_reachability
        assert result.before.permission.status == status
        assert (
            result.before.established_destinations == result.after.reachable_queues == (_queue_id("orders", "mapped"),)
        )
        assert result.before.reachable_queues == ()
        assert result.gained == gained
        assert bool(result.undetermined) == (status == PermissionOperationStatus.UNDETERMINED)


@pytest.mark.parametrize("default_node", [False, True])
def test_default_routes_use_exact_queue_identity_with_or_without_a_graph_node(default_node: bool) -> None:
    auditor = _capture(exchanges=[_exchange("", _VHOST)] if default_node else [], omit=("bindings",))
    batch = replace(
        _BATCH, questions=tuple(replace(_QUESTION, exchange="", routing_key=k) for k in ("orders", "", None))
    )
    normal, empty, unspecified = auditor.publication_reachability(batch)
    assert (normal.origin in auditor.topology.all_node_ids) == default_node
    assert normal.permission.checks[0].subject == "amq.default"
    assert normal.reachable_queues == (_queue_id("orders"),) and not normal.open_branch
    assert empty.permission.question.routing_key == ""
    assert empty.reachable_queues == ()
    assert empty.status_for(_queue_id("orders")) == PublicationQueueStatus.UNREACHABLE
    assert unspecified.permission.question.routing_key is None
    assert unspecified.conditional_destinations == (_queue_id("archive"), _queue_id("orders"))
    assert unspecified.reachable_queues == ()
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert transferred.publication_reachability(batch) == (normal, empty, unspecified)

    incomplete = _capture(exchanges=[], omit=("queues", "bindings"))
    (missing,) = incomplete.publication_reachability(replace(batch, questions=batch.questions[:1]))
    assert missing.open_branch and missing.issues[0].reason == RoutingUncertainty.QUEUES_NOT_CAPTURED
    assert missing.status_for(_queue_id("orders")) == PublicationQueueStatus.UNDETERMINED
    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(incomplete.topology)))
    assert restored.publication_reachability(replace(batch, questions=batch.questions[:1])) == (missing,)


def test_default_route_with_an_observed_only_queue_leaves_absence_undetermined() -> None:
    capture = _capture(queues=[], exchanges=[])
    auditor = ClusterAuditor(capture.definitions, queues=[_observed_queue("orders", _VHOST)], exchanges=[])
    batch = replace(_BATCH, questions=(replace(_QUESTION, exchange="", routing_key="orders"),))
    (result,) = auditor.publication_reachability(batch)
    assert result.reachable_queues == result.established_destinations == ()
    assert result.open_branch
    assert result.issues[0].resource == _queue_id("orders")
    assert result.status_for(_queue_id("orders")) == PublicationQueueStatus.UNDETERMINED
    restored = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert restored.publication_reachability(batch) == (result,)
    (change,) = auditor.compare(
        _capture(), cluster_id="mapped", publication_reachability=batch
    ).publication_reachability
    assert change.gained == ()
    assert change.undetermined[0].before == PublicationQueueStatus.UNDETERMINED


def test_cycles_parallel_paths_and_an_unresolved_branch_keep_proven_destinations() -> None:
    relay = {**_exchange("relay", _VHOST, "fanout"), "internal": True}
    auditor = _capture(
        exchanges=[_exchange("events", _VHOST, "topic"), relay],
        bindings=[
            _ORDER_BINDING,
            _binding("events", "relay", _KEY, vhost=_VHOST, destination_type="exchange"),
            _binding("relay", "events", vhost=_VHOST, destination_type="exchange"),
            _binding("relay", "orders", vhost=_VHOST),
            _binding("relay", "missing", vhost=_VHOST, destination_type="exchange"),
        ],
    )
    publish, internal, missing = auditor.publication_reachability(
        replace(
            _BATCH, questions=(_QUESTION, replace(_QUESTION, exchange="relay"), replace(_QUESTION, exchange="missing"))
        )
    )
    assert publish.open_branch
    assert publish.reachable_queues == (_queue_id("orders"),)
    assert publish.status_for(_queue_id("archive")) == PublicationQueueStatus.UNDETERMINED
    assert internal.permission.applicability == PermissionOperationApplicability.INAPPLICABLE
    assert internal.established_destinations == (_queue_id("orders"),)
    assert internal.status_for(_queue_id("orders")) == PublicationQueueStatus.UNREACHABLE
    assert missing.open_branch and missing.established_destinations == ()
    assert missing.issues[0].reason == RoutingUncertainty.MISSING_RESOURCE


def test_alternate_and_headers_keep_conditional_evidence_and_stop_at_the_queue() -> None:
    target = _exchange("fallback", _VHOST, "fanout")
    auditor = _capture(
        exchanges=[_exchange("events", _VHOST, "headers", **{"alternate-exchange": "fallback"}), target],
        queues=[_queue("orders", _VHOST, **{"x-dead-letter-exchange": "fallback"}), _queue("archive", _VHOST)],
        bindings=[
            _binding("events", "orders", vhost=_VHOST, arguments={"kind": "order"}),
            _binding("fallback", "archive", vhost=_VHOST),
        ],
    )
    (conditional,) = auditor.publication_reachability(_BATCH)
    assert conditional.conditional_destinations == (_queue_id("archive"), _queue_id("orders"))
    assert not conditional.open_branch and conditional.reachable_queues == ()
    assert conditional.issues[0].reason == RoutingUncertainty.MESSAGE_HEADERS_NOT_CAPTURED

    configured = _capture(
        exchanges=[_exchange("events", _VHOST, "direct", **{"alternate-exchange": "fallback"}), target],
        bindings=[_binding("fallback", "archive", vhost=_VHOST)],
    )
    assert configured.publication_reachability(_BATCH)[0].reachable_queues == (_queue_id("archive"),)
    terminal = _capture(
        exchanges=[_exchange("events", _VHOST), target],
        queues=[_queue("orders", _VHOST, **{"x-dead-letter-exchange": "fallback"}), _queue("archive", _VHOST)],
        bindings=[_ORDER_BINDING, _binding("fallback", "archive", vhost=_VHOST)],
    )
    assert terminal.publication_reachability(_BATCH)[0].reachable_queues == (_queue_id("orders"),)
    plugin = _capture(exchanges=[_exchange("events", _VHOST, "plugin")])
    (unsupported,) = plugin.publication_reachability(_BATCH)
    assert unsupported.open_branch and unsupported.reachable_queues == ()
    assert unsupported.issues[0].reason == RoutingUncertainty.UNSUPPORTED_ROUTING_SEMANTICS
    unavailable = _capture(
        exchanges=[_exchange("events", _VHOST, "headers")],
        bindings=[_binding("events", "orders", vhost=_VHOST, arguments={"kind": "[redacted 1]"})],
    )
    (incomplete,) = unavailable.publication_reachability(_BATCH)
    assert incomplete.conditional_destinations == (_queue_id("orders"),)
    assert incomplete.issues[0].reason == RoutingUncertainty.INCOMPLETE_BINDING


def test_origin_key_traces_are_shared_in_caller_order_and_comparison_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    auditor = _capture()
    actual_trace = _ExchangeRouter._trace
    traces: list[tuple[NodeId, str | None]] = []

    def trace(router: _ExchangeRouter, origin: NodeId, routing_key: str | None) -> _RoutingEvidence:
        traces.append((origin, routing_key))
        return actual_trace(router, origin, routing_key)

    monkeypatch.setattr(_ExchangeRouter, "_trace", trace)
    assert auditor.compare(auditor, cluster_id="mapped").publication_reachability == ()
    assert auditor.explain_permission_operations(_BATCH) and auditor.permission_exposure()
    assert traces == []
    denied = replace(_QUESTION, principal="other")
    batch = replace(_BATCH, questions=(_QUESTION, denied, _QUESTION, replace(_QUESTION, routing_key="")))
    rows = auditor.publication_reachability(batch)
    assert tuple(row.permission.question for row in rows) == batch.questions
    assert rows[0] == rows[2]
    assert rows[1].reachable_queues == () and rows[1].established_destinations == rows[0].reachable_queues
    assert [key for _, key in traces] == [_KEY, ""]
    traces.clear()
    assert (
        len(auditor.compare(auditor, cluster_id="mapped", publication_reachability=batch).publication_reachability) == 4
    )
    assert [key for _, key in traces] == [_KEY, "", _KEY, ""]

    invalid = replace(
        _BATCH, questions=(PermissionOperationQuestion("publisher", _VHOST, "basic.consume", queue="orders"),)
    )
    with pytest.raises(TopologyAnalysisError, match=r"basic\.publish"):
        auditor.publication_reachability(invalid)
    with pytest.raises(TopologyAnalysisError, match=r"basic\.publish"):
        compare_captures(auditor, auditor, cluster_id="mapped", publication_reachability=invalid)


@pytest.mark.parametrize("observed_type", ["direct", "fanout"])
def test_conflicting_intermediate_exchange_type_cannot_establish_or_exclude_a_route(observed_type: str) -> None:
    observed_relay = ExchangeResponse.model_validate({**_exchange("relay", _VHOST, observed_type), "internal": True})
    direct, fanout = (
        _capture(
            exchanges=[_exchange("events", _VHOST), {**_exchange("relay", _VHOST, declared_type), "internal": True}],
            bindings=[
                _ARCHIVE_BINDING,
                _binding("events", "relay", _KEY, vhost=_VHOST, destination_type="exchange"),
                _binding("relay", "orders", "unrelated", vhost=_VHOST),
            ],
            observations=(observed_relay,),
        )
        for declared_type in ("direct", "fanout")
    )
    mapping = "different-cluster-mapping"
    orders, archive = _queue_id("orders", mapping), _queue_id("archive", mapping)
    disputed_capture = fanout if observed_type == "direct" else direct
    for left, right in ((direct, fanout), (fanout, direct)):
        report = left.compare(right, cluster_id=mapping, publication_reachability=_BATCH)
        assert report == compare_captures(left, right, cluster_id=mapping, publication_reachability=_BATCH)
        (change,) = report.publication_reachability
        assert change.before.permission == change.after.permission
        assert change.before.permission.status == PermissionOperationStatus.PASS
        assert not change.gained and not change.lost
        disputed, agreed = (change.before, change.after) if left is disputed_capture else (change.after, change.before)
        assert disputed.reachable_queues == (archive,)
        assert disputed.open_branch and disputed.status_for(orders) == PublicationQueueStatus.UNDETERMINED
        assert [(issue.resource, issue.reason) for issue in disputed.issues] == [
            (NodeId(_VHOST, "relay", NodeKind.EXCHANGE, mapping), RoutingUncertainty.CONFLICTING_EXCHANGE_TYPES)
        ]
        assert not agreed.open_branch
        assert agreed.status_for(orders) == (
            PublicationQueueStatus.REACHABLE if observed_type == "fanout" else PublicationQueueStatus.UNREACHABLE
        )
        if observed_type == "fanout":
            assert len(change.undetermined) == 1 and change.undetermined[0].queue == orders


def test_conflicting_exchange_type_on_alternate_path_survives_trusted_transfer() -> None:
    observed = ExchangeResponse.model_validate(_exchange("relay", _VHOST, "direct"))
    auditor = _capture(
        exchanges=[
            _exchange("events", _VHOST),
            _exchange("empty", _VHOST, **{"alternate-exchange": "relay"}),
            _exchange("relay", _VHOST, "fanout"),
        ],
        bindings=[
            _ARCHIVE_BINDING,
            _binding("events", "empty", _KEY, vhost=_VHOST, destination_type="exchange"),
            _binding("relay", "orders", "unrelated", vhost=_VHOST),
        ],
        observations=(observed,),
    )
    (result,) = auditor.publication_reachability(_BATCH)
    assert result.reachable_queues == (_queue_id("archive"),)
    assert result.status_for(_queue_id("orders")) == PublicationQueueStatus.UNDETERMINED
    assert result.issues[0].resource.name == "relay"
    assert result.issues[0].reason == RoutingUncertainty.CONFLICTING_EXCHANGE_TYPES
    trusted = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert trusted.publication_reachability(_BATCH) == (result,)
    assert auditor.exchange_routing_coverage(routing_key=_KEY) == trusted.exchange_routing_coverage(routing_key=_KEY)
    graph_routes = next(
        row for row in auditor.exchange_routing_coverage(routing_key=_KEY) if row.exchange.id.name == "events"
    )
    assert graph_routes.destinations == (_queue_id("archive"), _queue_id("orders"))


def test_unreferenced_observed_origin_has_same_closed_trace_as_unrelated_binding() -> None:
    observed = ExchangeResponse.model_validate(_exchange("amq.topic", _VHOST, "topic"))
    batch = replace(_BATCH, questions=(replace(_QUESTION, exchange="amq.topic"),))
    empty, unrelated, matching = (
        _capture(exchanges=[], bindings=bindings, observations=(observed,))
        for bindings in (
            [],
            [_binding("amq.topic", "orders", "unrelated", vhost=_VHOST)],
            [_binding("amq.topic", "orders", _KEY, vhost=_VHOST)],
        )
    )
    origin = NodeId(_VHOST, "amq.topic", NodeKind.EXCHANGE)
    assert origin not in empty.topology.all_node_ids
    assert origin in unrelated.topology.all_node_ids
    (closed,) = empty.publication_reachability(batch)
    assert closed.permission.status == PermissionOperationStatus.PASS
    assert closed == unrelated.publication_reachability(batch)[0]
    assert closed.status_for(_queue_id("orders")) == PublicationQueueStatus.UNREACHABLE
    assert closed.issues == () and not closed.open_branch
    replay = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(empty.topology)))
    assert replay.publication_reachability(batch) == (closed,)
    assert origin not in replay.topology.all_node_ids

    for before in (empty, unrelated, replay):
        expected = (_queue_id("orders", "replacement-id"),)
        (gain,) = before.compare(
            matching, cluster_id="replacement-id", publication_reachability=batch
        ).publication_reachability
        (loss,) = compare_captures(
            matching, before, cluster_id="replacement-id", publication_reachability=batch
        ).publication_reachability
        assert gain.gained == loss.lost == expected


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("bindings", RoutingUncertainty.BINDINGS_NOT_CAPTURED),
        ("policies", RoutingUncertainty.POLICY_SELECTION_NOT_CAPTURED),
        ("alternate-policy", RoutingUncertainty.POLICY_SELECTION_NOT_CAPTURED),
        ("arguments", RoutingUncertainty.EXCHANGE_ARGUMENTS_NOT_CAPTURED),
        ("type", RoutingUncertainty.UNSUPPORTED_ROUTING_SEMANTICS),
        ("observation", RoutingUncertainty.MISSING_RESOURCE),
    ],
)
def test_observed_origin_does_not_assume_a_closed_trace(missing: str, reason: RoutingUncertainty) -> None:
    row = _exchange("amq.topic", _VHOST, "plugin" if missing == "type" else "topic")
    if missing == "arguments":
        del row["arguments"]
    observation = () if missing == "observation" else (ExchangeResponse.model_validate(row),)
    policies = (
        [
            _policy(
                "possible-alternate",
                "^amq",
                "exchanges",
                0,
                vhost=_VHOST,
                definition={"alternate-exchange": "fallback"},
            )
        ]
        if missing == "alternate-policy"
        else []
    )
    auditor = _capture(exchanges=[], bindings=[], policies=policies, observations=observation, omit=(missing,))
    batch = replace(_BATCH, questions=(replace(_QUESTION, exchange="amq.topic"),))
    (result,) = auditor.publication_reachability(batch)
    assert result.open_branch
    assert result.status_for(_queue_id("orders")) == PublicationQueueStatus.UNDETERMINED
    assert [(issue.resource.name, issue.reason) for issue in result.issues] == [("amq.topic", reason)]
