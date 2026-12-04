"""Exercise catch-all selection evidence and declaration-only policy ties."""

from __future__ import annotations

import json
import pickle
from dataclasses import FrozenInstanceError
from typing import TYPE_CHECKING

import pytest
from tests.shared.parser_fixtures import _exchange, _observed_queue, _policy, _queue, _response, _vhost

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
from rabbitmq_management_sdk.topology import (
    CatchAllPolicyScope,
    NodeId,
    NodeKind,
    PolicyDeclaration,
    PolicyId,
    PolicyKind,
    PolicySelection,
    PolicySelectionStatus,
    PolicyShadowing,
    PotentialPolicyPriorityTie,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _operator_policy(name: str, pattern: str, scope: str, priority: int) -> dict[str, object]:
    return {
        "component": "operator_policy",
        "name": name,
        "vhost": "v",
        "value": {"pattern": pattern, "apply-to": scope, "priority": priority, "definition": {}},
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
