"""Exercise catch-all selection evidence and declaration-only policy ties."""

from __future__ import annotations

import json
import pickle
from dataclasses import FrozenInstanceError, replace
from typing import TYPE_CHECKING

import pytest
from tests.shared.parser_fixtures import _exchange, _observed_queue, _policy, _queue, _response, _vhost

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
from rabbitmq_management_sdk.topology import (
    CatchAllPolicyScope,
    ConfigurationStatus,
    NodeId,
    NodeKind,
    PolicyDeclaration,
    PolicyExchangeReference,
    PolicyExchangeReferenceKind,
    PolicyExchangeReferenceStatus,
    PolicyId,
    PolicyInventory,
    PolicyKind,
    PolicyPriorityTieConsequence,
    PolicySelection,
    PolicySelectionStatus,
    PolicySettingDifference,
    PolicyShadowing,
    PotentialPolicyPriorityTie,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _operator_policy(
    name: str, pattern: str, scope: str, priority: int | float, *, definition: dict[str, object] | None = None
) -> dict[str, object]:
    return {
        "component": "operator_policy",
        "name": name,
        "vhost": "v",
        "value": {"pattern": pattern, "apply-to": scope, "priority": priority, "definition": definition or {}},
    }


def test_catch_all_coverage_keeps_broker_selection_during_a_tie_and_replays(tmp_path: Path) -> None:
    cluster_id = "broker-id"
    exchange = _exchange("events", "v")
    definitions = _response(
        rabbitmq_version="4.3.8",
        global_parameters=[{"name": "internal_cluster_id", "value": cluster_id}],
        vhosts=[_vhost("v", "quorum"), _vhost("other", "quorum")],
        policies=[
            _policy("shared", ".*", "all", 10, vhost="v"),
            _policy("quorums", ".*", "quorum_queues", 10, vhost="v"),
            _policy("anchored", "^.*$", "queues", 10, vhost="v"),
        ],
        parameters=[_operator_policy("shared", ".*", "queues", 10)],
        queues=[_queue(name, "v") for name in ("unobserved", "explicit-null", "chosen")] + [_queue("outside", "other")],
        exchanges=[exchange],
    )
    queues = [
        _observed_queue("observed-quorum", "v"),
        _observed_queue("observed-classic", "v", type="classic", arguments={"x-queue-type": "classic"}),
        _observed_queue("explicit-null", "v", policy=None, operator_policy=None),
        _observed_queue("chosen", "v", policy="shared", operator_policy="shared"),
    ]
    exchanges = [ExchangeResponse.model_validate(exchange)]
    auditor = ClusterAuditor(definitions, queues=queues, exchanges=exchanges)
    operator = PolicyDeclaration(PolicyId("v", "shared", PolicyKind.OPERATOR, cluster_id), ".*", "queues", 10)
    quorum = PolicyDeclaration(PolicyId("v", "quorums", PolicyKind.REGULAR, cluster_id), ".*", "quorum_queues", 10)
    regular = PolicyDeclaration(PolicyId("v", "shared", PolicyKind.REGULAR, cluster_id), ".*", "all", 10)
    chosen = NodeId("v", "chosen", NodeKind.QUEUE, cluster_id)
    explicit_null = NodeId("v", "explicit-null", NodeKind.QUEUE, cluster_id)
    expected_scopes = (
        CatchAllPolicyScope(
            operator,
            (chosen,),
            tuple(
                PolicySelection(NodeId("v", name, NodeKind.QUEUE, cluster_id), PolicyKind.OPERATOR)
                for name in ("observed-classic", "observed-quorum", "unobserved")
            ),
        ),
        CatchAllPolicyScope(
            quorum,
            (),
            tuple(
                PolicySelection(NodeId("v", name, NodeKind.QUEUE, cluster_id), PolicyKind.REGULAR)
                for name in ("observed-quorum", "unobserved")
            ),
        ),
        CatchAllPolicyScope(
            regular,
            (chosen,),
            (
                PolicySelection(NodeId("v", "events", NodeKind.EXCHANGE, cluster_id), PolicyKind.REGULAR),
                *(
                    PolicySelection(NodeId("v", name, NodeKind.QUEUE, cluster_id), PolicyKind.REGULAR)
                    for name in ("observed-classic", "observed-quorum", "unobserved")
                ),
            ),
        ),
    )
    expected_ties = (PotentialPolicyPriorityTie(quorum, regular),)

    definitions_path = tmp_path / "definitions.json"
    definitions_path.write_text(definitions.model_dump_json(by_alias=True, exclude_unset=True))
    queues_path = tmp_path / "queues.json"
    queues_path.write_text(
        json.dumps([row.model_dump(mode="json", by_alias=True, exclude_unset=True) for row in queues])
    )
    exchanges_path = tmp_path / "exchanges.json"
    exchanges_path.write_text(
        json.dumps([row.model_dump(mode="json", by_alias=True, exclude_unset=True) for row in exchanges])
    )
    replay = ClusterAuditor.from_files(definitions_path, queues_path=queues_path, exchanges_path=exchanges_path)
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))

    for source in (auditor, replay, transferred):
        scopes = source.catch_all_policy_scopes()
        ties = source.potential_policy_priority_ties()
        assert scopes == expected_scopes
        assert ties == expected_ties
        assert tuple(row for row in source.policy_inventory().selections if row.resource == explicit_null) == (
            PolicySelection(explicit_null, PolicyKind.REGULAR, PolicySelectionStatus.NO_SELECTION),
            PolicySelection(explicit_null, PolicyKind.OPERATOR, PolicySelectionStatus.NO_SELECTION),
        )
        report = source.audit()
        assert report.catch_all_policy_scopes == scopes
        assert report.potential_policy_priority_ties == ties

    with pytest.raises(FrozenInstanceError):
        scopes[0].selected_resources = ()  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        ties[0].first = regular  # type: ignore[misc]


def test_priority_ties_for_identical_non_catch_all_patterns_without_resources() -> None:
    pattern = r"^orders\."
    policies = [
        _policy(name, pattern, name, 4, vhost="v")
        for name in ("all", "classic_queues", "exchanges", "queues", "quorum_queues", "streams")
    ] + [
        _policy("other-vhost", pattern, "queues", 4, vhost="elsewhere"),
        _policy("different-priority", pattern, "queues", 5, vhost="v"),
        _policy("different-pattern", r"^orders\..*", "queues", 4, vhost="v"),
        _policy("queues", pattern, "queues", 4, vhost="v"),
    ]
    parameters = [
        _operator_policy("all", pattern, "all", 4),
        _operator_policy("queues", pattern, "queues", 4),
        _operator_policy("unreadable", pattern, "invalid-scope", 4),
    ]
    auditor = ClusterAuditor(_response(policies=policies, parameters=parameters))
    reordered = ClusterAuditor(_response(policies=policies[::-1], parameters=parameters[::-1]))

    ties = auditor.potential_policy_priority_ties()
    assert ties == reordered.potential_policy_priority_ties()
    assert not auditor.topology.nodes
    assert not auditor.catch_all_policy_scopes()
    assert [(row.first.id.kind, row.first.id.name, row.second.id.name) for row in ties] == [
        (PolicyKind.OPERATOR, "all", "queues"),
        (PolicyKind.REGULAR, "all", "classic_queues"),
        (PolicyKind.REGULAR, "all", "exchanges"),
        (PolicyKind.REGULAR, "all", "queues"),
        (PolicyKind.REGULAR, "all", "quorum_queues"),
        (PolicyKind.REGULAR, "all", "streams"),
        (PolicyKind.REGULAR, "classic_queues", "queues"),
        (PolicyKind.REGULAR, "queues", "quorum_queues"),
        (PolicyKind.REGULAR, "queues", "streams"),
    ]
    assert auditor.policy_priority_tie_consequences() == tuple(
        PolicyPriorityTieConsequence(tie, (), (), (), ()) for tie in ties
    )


def test_tie_consequences_compare_scoped_declarations_and_keep_observed_names_separate() -> None:
    pattern = r"^orders\."
    policies = [
        _policy(
            "a",
            pattern,
            "all",
            10,
            vhost="v",
            definition={
                "alternate-exchange": "elsewhere",
                "dead-letter-exchange": "",
                "expires": None,
                "max-length-bytes": 100,
                "message-ttl": 1000,
                "overflow": "drop-head",
                "plugin-key": {"list": [1, 2]},
            },
        ),
        _policy(
            "b",
            pattern,
            "quorum_queues",
            10,
            vhost="v",
            definition={"message-ttl": 6000, "overflow": "reject-publish", "max-length-bytes": 100},
        ),
    ]
    operators = [
        _operator_policy("a", pattern, "queues", 10, definition={"max-length-bytes": 500}),
        _operator_policy("b", pattern, "quorum_queues", 10, definition={"max-length-bytes": 600}),
    ]
    queues = [_queue("orders.a", "v"), _queue("orders.classic", "v", **{"x-queue-type": "classic"})]
    exchange = _exchange("orders.exchange", "v")
    observed_queues = [
        _observed_queue("orders.a", "v", policy="a", operator_policy="b"),
        _observed_queue("orders.b", "v", policy="b", operator_policy="a"),
        _observed_queue("orders.null", "v", policy=None, operator_policy=None),
        _observed_queue("orders.missing", "v"),
        _observed_queue("orders.classic", "v", type="classic", arguments={"x-queue-type": "classic"}, policy="a"),
    ]
    auditor = ClusterAuditor(
        _response(
            vhosts=[_vhost("v", "quorum")], queues=queues, exchanges=[exchange], policies=policies, parameters=operators
        ),
        queues=observed_queues,
        exchanges=[ExchangeResponse.model_validate({**exchange, "policy": "a"})],
    )
    operator_tie, regular_tie = auditor.potential_policy_priority_ties()
    a = NodeId("v", "orders.a", NodeKind.QUEUE)
    b = NodeId("v", "orders.b", NodeKind.QUEUE)
    results = auditor.policy_priority_tie_consequences()
    assert results == (
        PolicyPriorityTieConsequence(
            operator_tie, (PolicySettingDifference("max-length-bytes", 500, 600, ("quorum",)),), (), (b,), (a,)
        ),
        PolicyPriorityTieConsequence(
            regular_tie,
            (
                PolicySettingDifference("dead-letter-exchange", "", None, ("quorum",)),
                PolicySettingDifference("message-ttl", 1000, 6000, ("quorum",)),
                PolicySettingDifference("overflow", "drop-head", "reject-publish", ("quorum",)),
            ),
            ("expires",),
            (a,),
            (b,),
        ),
    )
    assert auditor.audit().policy_priority_tie_consequences == results
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert transferred.policy_priority_tie_consequences() == results
    with pytest.raises(FrozenInstanceError):
        results[1].differences[0].first_value = "other"  # type: ignore[misc]

    inventory = auditor.policy_inventory()
    without_settings = replace(
        auditor.topology, policy_inventory=PolicyInventory(inventory.policies, inventory.selections)
    )
    _, missing = ClusterAuditor.from_topology(without_settings).policy_priority_tie_consequences()
    assert missing.differences == ()
    assert "message-ttl" in missing.unavailable_keys
    assert missing.first_selected_resources == (a,)


def test_tie_consequences_preserve_literal_exchange_names_and_mark_opaque_settings_unavailable(tmp_path: Path) -> None:
    first = _policy(
        "a",
        ".*",
        "queues",
        1,
        vhost="v",
        definition={"dead-letter-exchange": "orders://parking", "dead-letter-routing-key": "token=sample"},
    )
    second = _policy(
        "b",
        ".*",
        "queues",
        1,
        vhost="v",
        definition={"dead-letter-exchange": "amq.direct", "dead-letter-routing-key": "[redacted 1]"},
    )
    for exchange_is_present in (True, False):
        exchanges = [_exchange("orders://parking", "v")] if exchange_is_present else []
        definitions = _response(vhosts=[_vhost("v")], exchanges=exchanges, policies=[second, first, first])
        auditor = ClusterAuditor(definitions)
        (result,) = auditor.policy_priority_tie_consequences()
        assert result.first_selected_resources == result.second_selected_resources == ()
        assert "sample" not in repr(result)
        if exchange_is_present:
            assert result.differences == (
                PolicySettingDifference(
                    "dead-letter-exchange", "orders://parking", "amq.direct", ("classic", "quorum")
                ),
            )
            assert result.unavailable_keys == ("dead-letter-routing-key",)
        else:
            assert result.differences == ()
            assert result.unavailable_keys == ("dead-letter-exchange", "dead-letter-routing-key")

        definitions_path = tmp_path / "definitions.json"
        definitions_path.write_text(definitions.model_dump_json(by_alias=True, exclude_unset=True))
        assert ClusterAuditor.from_files(definitions_path).policy_priority_tie_consequences() == (result,)


def test_tie_consequences_distinguish_conflicting_duplicate_definitions_from_equal_settings() -> None:
    first = _policy("a", ".*", "all", 1, vhost="v", definition={"max-length-bytes": 10, "max-age": "1D"})
    duplicate = {**first, "definition": {"max-length-bytes": 100, "max-age": "1D"}}
    second = _policy("b", ".*", "streams", 1, vhost="v", definition={"max-length-bytes": 10, "max-age": "1D"})
    base = ClusterAuditor(_response(policies=[first, first, second]))
    (equal,) = base.policy_priority_tie_consequences()
    assert not equal.differences and not equal.unavailable_keys

    auditor = ClusterAuditor(_response(policies=[first, duplicate, second]))
    (result,) = auditor.policy_priority_tie_consequences()
    assert result.tie == equal.tie
    assert result.differences == ()
    assert result.unavailable_keys == ("max-length-bytes",)
    reordered = ClusterAuditor(_response(policies=[second, duplicate, first]))
    assert reordered.audit().policy_priority_tie_consequences == (result,)
    assert base.topology != auditor.topology

    different = {**second, "definition": {"max-age": "2D"}}
    (changed,) = ClusterAuditor(_response(policies=[first, duplicate, different])).policy_priority_tie_consequences()
    assert changed.unavailable_keys == ("max-length-bytes",)
    assert changed.differences == (PolicySettingDifference("max-age", "1D", "2D", ("stream",)),)


def test_fractional_priority_ties_replay_without_rounding_or_crossing_policy_kinds(tmp_path: Path) -> None:
    pattern = r"^orders\."
    declarations = (("a", 1.5, 100), ("b", 1.5, 200), ("higher", 1.6, 300))
    policies = [
        _policy(name, pattern, "queues", priority, vhost="v", definition={"max-length-bytes": limit})
        for name, priority, limit in declarations
    ]
    operators = [
        _operator_policy(name, pattern, "queues", priority, definition={"max-length-bytes": limit})
        for name, priority, limit in declarations
    ]
    definitions_path = tmp_path / "definitions.json"
    definitions_path.write_text(json.dumps({"policies": policies, "parameters": operators}), encoding="utf-8")
    auditor = ClusterAuditor.from_files(definitions_path)
    findings = auditor.policy_priority_tie_consequences()

    assert [row.tie.first.id.kind for row in findings] == [PolicyKind.OPERATOR, PolicyKind.REGULAR]
    for row in findings:
        assert (row.tie.first.id.name, row.tie.second.id.name) == ("a", "b")
        assert row.tie.first.priority == row.tie.second.priority == 1.5
        assert row.differences == (
            PolicySettingDifference("max-length-bytes", 100, 200, ("classic", "quorum", "stream")),
        )
    shadowing = auditor.policy_shadowing()
    assert len(shadowing) == 4
    assert all([item.priority for item in row.higher_priority_policies] == [1.6] for row in shadowing)
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert (
        findings == auditor.audit().policy_priority_tie_consequences == transferred.policy_priority_tie_consequences()
    )


@pytest.mark.parametrize(
    ("extra_settings", "applicable"),
    [
        ({"message-ttl": 50}, ("classic", "quorum")),
        ({"max-age": "1D"}, ("stream",)),
        ({"target-group-size": 3}, ("quorum",)),
        ({"message-ttl": 50, "max-age": "1D"}, ()),
    ],
)
def test_tie_consequences_exclude_types_that_cannot_select_the_whole_policy(
    extra_settings: dict[str, object], applicable: tuple[str, ...]
) -> None:
    pattern = r"^orders\."
    auditor = ClusterAuditor(
        _response(
            rabbitmq_version="4.3.8",
            policies=[
                _policy("a", pattern, "all", 10, vhost="v", definition={"max-length-bytes": 100, **extra_settings}),
                _policy("b", pattern, "queues", 10, vhost="v", definition={"max-length-bytes": 200}),
            ],
        ),
        queues=[_observed_queue("orders.stream", "v", type="stream", arguments={"x-queue-type": "stream"}, policy="b")],
        exchanges=[],
    )
    (tie,) = auditor.potential_policy_priority_ties()
    (result,) = auditor.policy_priority_tie_consequences()
    assert result.tie == tie
    assert tuple(change for change in result.differences if change.key == "max-length-bytes") == (
        (PolicySettingDifference("max-length-bytes", 100, 200, applicable),) if applicable else ()
    )
    assert result.second_selected_resources == (NodeId("v", "orders.stream", NodeKind.QUEUE),)
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert transferred.audit().policy_priority_tie_consequences == (result,)


@pytest.mark.parametrize(
    ("selectors", "status"),
    [
        ({"policy": "", "operator_policy": ""}, PolicySelectionStatus.NOT_CAPTURED),
        ({}, PolicySelectionStatus.NOT_CAPTURED),
        ({"policy": None, "operator_policy": None}, PolicySelectionStatus.NO_SELECTION),
    ],
)
def test_empty_policy_selectors_replay_as_unavailable_for_inventory_and_routes(
    tmp_path: Path, selectors: dict[str, object], status: PolicySelectionStatus
) -> None:
    queues = [_queue(kind, "v", **{"x-queue-type": kind}) for kind in ("classic", "quorum")]
    exchange = _exchange("source", "v")
    definitions_path, queues_path, exchanges_path = (
        tmp_path / f"{name}.json" for name in ("definitions", "queues", "exchanges")
    )
    definitions_path.write_text(
        json.dumps(
            {
                "rabbitmq_version": "4.3.8",
                "vhosts": [_vhost("v")],
                "queues": queues,
                "exchanges": [exchange],
                "policies": [
                    _policy(
                        "route",
                        ".*",
                        "all",
                        10,
                        vhost="v",
                        definition={
                            "dead-letter-exchange": "parking",
                            "alternate-exchange": "other",
                        },
                    )
                ],
                "parameters": [_operator_policy("limit", ".*", "queues", 10, definition={"max-length-bytes": 100})],
            }
        ),
        encoding="utf-8",
    )
    observations = [
        _observed_queue(kind, "v", type=kind, arguments={"x-queue-type": kind}, **selectors)
        for kind in ("classic", "quorum")
    ]
    queues_path.write_text(
        json.dumps([row.model_dump(mode="json", by_alias=True, exclude_unset=True) for row in observations]),
        encoding="utf-8",
    )
    exchanges_path.write_text(json.dumps([{**exchange, **selectors}]), encoding="utf-8")

    auditor = ClusterAuditor.from_files(definitions_path, queues_path=queues_path, exchanges_path=exchanges_path)
    report = auditor.audit()
    assert len(report.policy_inventory.selections) == 6
    assert {row.status for row in report.policy_inventory.selections} == {status}
    assert not auditor.topology.edges
    unavailable = status is PolicySelectionStatus.NOT_CAPTURED
    assert all(row.dead_letter_route_unknown == unavailable for row in auditor.topology.queues)
    assert all(row.alternate_exchange_policy_unknown == unavailable for row in auditor.topology.exchanges)
    expected_setting = ConfigurationStatus.UNKNOWN if unavailable else ConfigurationStatus.UNSET
    assert {row.configuration.max_length_bytes.status for row in report.queue_limits} == {expected_setting}
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert transferred.audit() == report


def test_policy_shadowing_uses_eligible_types_for_both_declarations() -> None:
    auditor = ClusterAuditor(
        _response(
            policies=[
                _policy("low", "^review", "queues", 1, vhost="v", definition={"message-ttl": 1000}),
                _policy("stream-only", "^review", "queues", 2, vhost="v", definition={"max-age": "1D"}),
                _policy("high", "^review", "queues", 3, vhost="v", definition={"message-ttl": 2000}),
            ],
        )
    )

    (finding,) = auditor.policy_shadowing()
    assert finding.declaration.id.name == "low"
    assert [policy.id.name for policy in finding.higher_priority_policies] == ["high"]
    assert finding.covered_resource_types == ("classic", "quorum")
    assert finding.remaining_resource_types == ()
    assert finding.fully_shadowed


def test_policy_shadowing_combines_higher_priority_scopes_and_replays(tmp_path: Path) -> None:
    pattern = r"^orders\."
    policies = [
        _policy("all-base", pattern, "all", 0, vhost="v"),
        _policy("exchange-default", pattern, "exchanges", 10, vhost="v"),
        _policy("exchange-peer", pattern, "exchanges", 10, vhost="v"),
        _policy("queue-default", pattern, "queues", 10, vhost="v"),
        _policy("quorum-first", pattern, "quorum_queues", 20, vhost="v"),
        _policy("quorum-first", pattern, "quorum_queues", 20, vhost="v"),
        _policy("different-vhost", pattern, "all", 100, vhost="elsewhere"),
        _policy("different-pattern", r"^orders\..*", "all", 100, vhost="v"),
        _policy("ambiguous", pattern, "all", 100, vhost="v"),
        _policy("ambiguous", pattern, "queues", 101, vhost="v"),
    ]
    parameters = [
        _operator_policy("all-base", pattern, "queues", 200),
        _operator_policy("op-quorum", pattern, "quorum_queues", 100),
        _operator_policy("op-unreadable", pattern, "invalid-scope", 500),
    ]
    definitions = _response(policies=policies, parameters=parameters)
    auditor = ClusterAuditor(definitions)
    reordered = ClusterAuditor(_response(policies=policies[::-1], parameters=parameters[::-1]))
    definitions_path = tmp_path / "definitions.json"
    definitions_path.write_text(definitions.model_dump_json(by_alias=True, exclude_unset=True))
    replay = ClusterAuditor.from_files(definitions_path)
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))

    shadowing = auditor.policy_shadowing()
    assert not auditor.topology.nodes
    assert [(row.declaration.id.kind, row.declaration.id.name) for row in shadowing] == [
        (PolicyKind.OPERATOR, "op-quorum"),
        (PolicyKind.REGULAR, "all-base"),
        (PolicyKind.REGULAR, "queue-default"),
    ]
    operator, full, partial = shadowing
    assert isinstance(full, PolicyShadowing)
    assert [item.id.name for item in operator.higher_priority_policies] == ["all-base"]
    assert operator.covered_resource_types == ("quorum",)
    assert operator.fully_shadowed

    assert [item.id.name for item in full.higher_priority_policies] == [
        "exchange-default",
        "exchange-peer",
        "queue-default",
        "quorum-first",
    ]
    assert full.covered_resource_types == ("classic", "exchange", "quorum", "stream")
    assert full.remaining_resource_types == ()
    assert full.fully_shadowed

    assert [item.id.name for item in partial.higher_priority_policies] == ["quorum-first"]
    assert partial.covered_resource_types == ("quorum",)
    assert partial.remaining_resource_types == ("classic", "stream")
    assert not partial.fully_shadowed

    for source in (auditor, reordered, replay, transferred):
        assert source.policy_shadowing() == shadowing
        assert source.audit().policy_shadowing == shadowing
        (tie,) = source.potential_policy_priority_ties()
        assert (tie.first.id.name, tie.second.id.name) == ("exchange-default", "exchange-peer")

    with pytest.raises(FrozenInstanceError):
        partial.covered_resource_types = ()  # type: ignore[misc]


def test_policy_exchange_references_check_dormant_targets_in_the_policy_vhost() -> None:
    cluster_id = "broker-id"
    definitions = _response(
        global_parameters=[{"name": "internal_cluster_id", "value": cluster_id}],
        vhosts=[_vhost("v"), _vhost("other")],
        exchanges=[_exchange("visible", "v"), _exchange("shared", "other")],
        policies=[
            _policy("visible", "^future$", "queues", 1, vhost="v", definition={"dead-letter-exchange": "visible"}),
            _policy("null", "^future$", "all", 1, vhost="v", definition={"dead-letter-exchange": None}),
            _policy("default", "^future$", "queues", 1, vhost="v", definition={"dead-letter-exchange": ""}),
            _policy("built-in", "^future$", "exchanges", 1, vhost="v", definition={"alternate-exchange": "amq.topic"}),
            _policy(
                "combined",
                "^future$",
                "all",
                1,
                vhost="v",
                definition={"alternate-exchange": "shared", "dead-letter-exchange": "observed/%"},
            ),
        ],
        parameters=[
            {
                "component": "operator_policy",
                "name": "combined",
                "vhost": "v",
                "value": {
                    "pattern": "^future$",
                    "priority": 1,
                    "apply-to": "queues",
                    "definition": {"dead-letter-exchange": "observed/%"},
                },
            }
        ],
    )
    observations = [
        ExchangeResponse.model_validate({**_exchange("observed/%", "v"), "internal": True}),
        ExchangeResponse.model_validate({**_exchange("visible", "v"), "policy": None}),
        ExchangeResponse.model_validate({**_exchange("shared", "other"), "policy": None}),
    ]
    auditor = ClusterAuditor(definitions, queues=[], exchanges=observations)
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))

    references = auditor.policy_exchange_references()
    assert references == auditor.audit().policy_exchange_references == transferred.policy_exchange_references()
    assert all(row.selected_resources == () for row in auditor.policy_inventory().policies)
    assert not auditor.topology.edges
    assert {node.id.name for node in auditor.topology.exchanges} == {"visible", "shared"}

    alternate = PolicyExchangeReferenceKind.ALTERNATE_EXCHANGE
    dlx = PolicyExchangeReferenceKind.DEAD_LETTER_EXCHANGE
    present = PolicyExchangeReferenceStatus.PRESENT
    assert references == tuple(
        PolicyExchangeReference(
            PolicyId("v", policy, policy_kind, cluster_id),
            kind,
            NodeId("v", target, NodeKind.EXCHANGE, cluster_id),
            status,
        )
        for policy, policy_kind, kind, target, status in (
            ("combined", PolicyKind.OPERATOR, dlx, "observed/%", present),
            ("built-in", PolicyKind.REGULAR, alternate, "amq.topic", present),
            ("combined", PolicyKind.REGULAR, alternate, "shared", PolicyExchangeReferenceStatus.MISSING),
            ("combined", PolicyKind.REGULAR, dlx, "observed/%", present),
            ("default", PolicyKind.REGULAR, dlx, "", present),
            ("visible", PolicyKind.REGULAR, dlx, "visible", present),
        )
    )


@pytest.mark.parametrize(
    ("name", "without_match", "with_match"),
    [
        ("[redacted]", PolicyExchangeReferenceStatus.UNDETERMINED, PolicyExchangeReferenceStatus.UNDETERMINED),
        ("[redacted 1]", PolicyExchangeReferenceStatus.UNDETERMINED, PolicyExchangeReferenceStatus.UNDETERMINED),
        ("orders.[redacted 1]", PolicyExchangeReferenceStatus.MISSING, PolicyExchangeReferenceStatus.PRESENT),
        ("", PolicyExchangeReferenceStatus.PRESENT, PolicyExchangeReferenceStatus.PRESENT),
    ],
)
@pytest.mark.parametrize("matching_exchange", [False, True], ids=["empty-listing", "matching-listing"])
def test_policy_exchange_references_keep_redacted_targets_undetermined(
    name: str,
    without_match: PolicyExchangeReferenceStatus,
    with_match: PolicyExchangeReferenceStatus,
    matching_exchange: bool,
) -> None:
    definitions = _response(
        vhosts=[_vhost("v")],
        policies=[
            _policy(
                "future",
                "^future$",
                "all",
                1,
                vhost="v",
                definition={"alternate-exchange": name, "dead-letter-exchange": name},
            ),
        ],
    )
    observations = [ExchangeResponse.model_validate(_exchange(name, "v"))] if matching_exchange else []
    auditor = ClusterAuditor(definitions, queues=[], exchanges=observations)
    expected_status = with_match if matching_exchange else without_match
    assert auditor.policy_exchange_references() == tuple(
        PolicyExchangeReference(
            PolicyId("v", "future", PolicyKind.REGULAR), kind, NodeId("v", name, NodeKind.EXCHANGE), expected_status
        )
        for kind in (PolicyExchangeReferenceKind.ALTERNATE_EXCHANGE, PolicyExchangeReferenceKind.DEAD_LETTER_EXCHANGE)
    )


def test_policy_exchange_references_distinguish_export_absence_from_complete_listing(tmp_path: Path) -> None:
    definitions = _response(
        vhosts=[_vhost("v")],
        policies=[_policy("parking", "^future$", "queues", 1, vhost="v", definition={"dead-letter-exchange": "old"})],
    )
    definitions_path = tmp_path / "definitions.json"
    definitions_path.write_text(definitions.model_dump_json(by_alias=True, exclude_unset=True))
    (uncertain,) = ClusterAuditor.from_files(definitions_path).policy_exchange_references()
    assert uncertain.status == PolicyExchangeReferenceStatus.UNDETERMINED

    queues_path, exchanges_path = tmp_path / "queues.json", tmp_path / "exchanges.json"
    queues_path.write_text("[]")
    exchanges_path.write_text("[]")
    replay = ClusterAuditor.from_files(definitions_path, queues_path=queues_path, exchanges_path=exchanges_path)
    (missing,) = replay.policy_exchange_references()
    assert missing.target == uncertain.target
    assert missing.status == PolicyExchangeReferenceStatus.MISSING
