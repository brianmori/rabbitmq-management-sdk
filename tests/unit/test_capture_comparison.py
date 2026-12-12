"""Exercise the public comparison with captured declarations and observations."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import TYPE_CHECKING

import pytest
from tests.shared.parser_fixtures import _binding, _exchange, _observed_queue, _policy, _queue, _response, _vhost

from rabbitmq_management_sdk import ClusterAuditor, TopologyAnalysisError, compare_captures
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import (
    BindingComparison,
    ComparisonEvidence,
    ComparisonGap,
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    NodeId,
    NodeKind,
    PolicyKind,
    PolicySelectionStatus,
    RoutingCondition,
    RoutingContract,
    RoutingIssue,
    RoutingUncertainty,
    RoutingVerdict,
    edge_sort_key,
)

if TYPE_CHECKING:
    from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse

pytestmark = pytest.mark.unit

_CLUSTER = "rabbitmq-cluster-id-example"
_VHOST = "orders"


def _capture(cluster_id: str | None = _CLUSTER, **sections: object) -> ClusterDefinitionsResponse:
    defaults: dict[str, object] = {
        "global_parameters": [{"name": "cluster_name", "value": "orders-broker"}],
        "vhosts": [_vhost(_VHOST)],
        "queues": [_queue("worker", _VHOST), _queue("archive", _VHOST)],
        "exchanges": [_exchange("events", _VHOST)],
        "bindings": [_binding("events", "worker", vhost=_VHOST), _binding("events", "archive", "log", vhost=_VHOST)],
    }
    if cluster_id is not None:
        defaults["global_parameters"] = [{"name": "internal_cluster_id", "value": cluster_id}]
    defaults.update(sections)
    return _response(**defaults)


def _contract(cluster_id: str | None = None) -> RoutingContract:
    return RoutingContract(
        "Worker receives the empty key",
        NodeId(_VHOST, "events", NodeKind.EXCHANGE, cluster_id),
        "",
        (RoutingCondition.exactly({NodeId(_VHOST, "worker", NodeKind.QUEUE, cluster_id)}),),
    )


def _worker_observation(**fields: object) -> QueueResponse:
    return _observed_queue("worker", _VHOST, type="classic", arguments={"x-queue-type": "classic"}, **fields)


def test_identical_and_reordered_exports_have_equal_results() -> None:
    definitions = _capture(
        bindings=[
            _binding("events", "worker", vhost=_VHOST, arguments={"b": 1, "a": {"two": 2, "one": None}}),
            _binding("events", "worker", vhost=_VHOST, arguments={"a": {"one": None, "two": 9}, "b": 1}),
            _binding("events", "worker", "other", vhost=_VHOST),
        ],
    )
    reordered = definitions.model_dump(by_alias=True, exclude_unset=True)
    for key in ("queues", "exchanges", "bindings"):
        reordered[key].reverse()
    reordered["bindings"][-1]["arguments"] = {"a": {"one": None, "two": 2}, "b": 1}

    auditor = ClusterAuditor(definitions, queues=[], exchanges=[])
    other = ClusterAuditor(ClusterDefinitionsResponse.model_validate(reordered), queues=[], exchanges=[])
    contracts = [_contract()]
    same = auditor.compare(auditor, routing_contracts=contracts)

    assert compare_captures(auditor, other, routing_contracts=contracts) == same
    assert same.bindings == BindingComparison()
    assert not (same.queues.added or same.queues.removed or same.queues.attributes)
    assert same.routing_contracts[0].before == same.routing_contracts[0].after
    assert same.routing_contracts[0].before.verdict is RoutingVerdict.SATISFIED
    with pytest.raises(FrozenInstanceError):
        same.cluster_id = "another"  # type: ignore[misc]


def test_removed_parallel_binding_changes_contract_and_preserves_binding_identity() -> None:
    removed = _binding("events", "worker", vhost=_VHOST, arguments={"nested": {"enabled": None}})
    retained = _binding("events", "worker", "other", vhost=_VHOST, arguments={"nested": {"enabled": None}})
    # This parallel binding shares both endpoints and the empty key, but has
    # different arguments. Remove it too so the contract stops being satisfied.
    parallel = _binding("events", "worker", vhost=_VHOST, arguments={"nested": {"enabled": False}})
    before = ClusterAuditor(_capture(bindings=[parallel, retained, removed]))
    after = ClusterAuditor(_capture(bindings=[retained]))
    result = compare_captures(before, after, routing_contracts=[_contract(_CLUSTER)])

    assert result.bindings.added == ()
    assert result.bindings.removed == tuple(sorted(result.bindings.removed, key=edge_sort_key))
    assert [(edge.routing_key, edge.arguments) for edge in result.bindings.removed] == [
        ("", '{"nested": {"enabled": false}}'),
        ("", '{"nested": {"enabled": null}}'),
    ]
    (routing,) = result.routing_contracts
    assert routing.before.verdict is RoutingVerdict.SATISFIED
    assert routing.after.verdict is RoutingVerdict.VIOLATED
    assert routing.before.result is not None
    assert routing.after.result is not None
    assert routing.before.result.established_destinations == (NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER),)
    assert routing.after.result.established_destinations == ()


def test_declaration_attributes_and_observed_policy_selections() -> None:
    regular = _policy("retention", r"^worker$", "queues", 10, vhost=_VHOST, definition={"message-ttl": 100})
    operator = {
        "component": "operator_policy",
        "vhost": _VHOST,
        "name": "operator",
        "value": {"pattern": r"^worker$", "apply-to": "queues", "definition": {"message-ttl": 200}, "priority": 0},
    }
    before = ClusterAuditor(
        _capture(policies=[regular], parameters=[operator]),
        queues=[_worker_observation(policy="retention", operator_policy=None)],
        exchanges=[],
    )
    after = ClusterAuditor(
        _capture(
            queues=[dict(_queue("worker", _VHOST, other=3), durable=False), _queue("new", _VHOST)],
            policies=[dict(regular, priority=11)],
            parameters=[operator],
        ),
        queues=[_worker_observation(policy=None, operator_policy="operator", durable=False)],
        exchanges=[],
    )
    result = before.compare(after)
    worker = NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER)

    assert result.queues.added == (NodeId(_VHOST, "new", NodeKind.QUEUE, _CLUSTER),)
    assert result.queues.removed == (NodeId(_VHOST, "archive", NodeKind.QUEUE, _CLUSTER),)
    (attributes,) = result.queues.attributes
    assert attributes.identity == worker
    assert attributes.changed_fields == ("arguments", "durable")
    assert attributes.indeterminate_fields == ()
    assert result.regular_policies.attributes[0].changed_fields == ("priority",)
    assert [
        (row.before.resource, row.before.kind, row.before.policy_name, row.after.policy_name)
        for row in result.policy_selections.changed
    ] == [(worker, PolicyKind.REGULAR, "retention", None), (worker, PolicyKind.OPERATOR, None, "operator")]


def test_effective_queue_settings_compare_resolved_values_when_policy_name_is_unchanged() -> None:
    def snapshot(cluster_id: str | None, ttl: int, length: int, byte_limit: int, exchange: str) -> ClusterAuditor:
        policy = _policy(
            "retention",
            ".*",
            "queues",
            10,
            vhost=_VHOST,
            definition={
                "message-ttl": ttl,
                "max-length": length,
                "max-length-bytes": byte_limit,
                "dead-letter-exchange": exchange,
            },
        )
        return ClusterAuditor(
            _capture(
                cluster_id,
                rabbitmq_version="4.3.8",
                queues=[
                    _queue("worker", _VHOST),
                    _queue(
                        "archive",
                        _VHOST,
                        **{"x-message-ttl": 30_000, "x-max-length-bytes": 100, "x-dead-letter-exchange": "parking"},
                    ),
                    _queue("outside", "other"),
                ],
                vhosts=[_vhost(_VHOST), _vhost("other")],
                policies=[policy],
                parameters=[
                    {
                        "component": "operator_policy",
                        "vhost": _VHOST,
                        "name": "cap",
                        "value": {
                            "pattern": ".*",
                            "apply-to": "queues",
                            "priority": 0,
                            "definition": {"max-length": 5},
                        },
                    }
                ],
            ),
            queues=[
                _observed_queue(
                    name,
                    _VHOST,
                    type="classic",
                    arguments={"x-queue-type": "classic"},
                    policy="retention",
                    operator_policy="cap",
                )
                for name in ("worker", "archive")
            ],
            exchanges=[],
        )

    before = snapshot(None, 3_600_000, 100, 1_000, "parking")
    after = snapshot(_CLUSTER, 60_000, 200, 2_000, "")
    report = before.compare(after, cluster_id=_CLUSTER, before_vhosts=[_VHOST], after_vhosts=[_VHOST])
    effective = report.effective_queue_settings
    assert report.policy_selections.changed == ()
    assert report.regular_policies.attributes[0].changed_fields == ("definition",)
    assert not effective.indeterminate
    assert all(row.queue == NodeId(_VHOST, "worker", NodeKind.QUEUE, _CLUSTER) for row in effective.changed)
    assert [(row.setting, row.before.value, row.after.value) for row in effective.changed] == [
        ("dead_letter_exchange", "parking", ""),
        ("max_length_bytes", 1_000, 2_000),
        ("message_ttl_ms", 3_600_000, 60_000),
    ]
    assert effective.changed[0].after.status is ConfigurationStatus.KNOWN
    ttl_change = effective.changed[-1]
    assert {(item.source, item.policy_name, item.value) for item in ttl_change.before.evidence} == {
        (ConfigurationSource.REGULAR_POLICY, "retention", 3_600_000),
    }

    transferred = (
        ClusterAuditor.from_topology(before.topology)
        .compare(after, cluster_id=_CLUSTER, before_vhosts=[_VHOST], after_vhosts=[_VHOST])
        .effective_queue_settings
    )
    assert transferred.changed == effective.changed
    assert transferred.unavailable == ()
    assert transferred.evidence == ComparisonEvidence(before=(ComparisonGap.DEFINITIONS_NOT_CAPTURED,))


def test_effective_queue_settings_distinguish_unavailable_from_unset() -> None:
    definitions = _capture(
        rabbitmq_version="4.2.9",
        queues=[_queue("worker", _VHOST)],
        bindings=[],
        policies=[
            _policy(
                "retention",
                ".*",
                "queues",
                10,
                vhost=_VHOST,
                definition={"message-ttl": 100, "dead-letter-exchange": "parking"},
            )
        ],
    )
    possible = ClusterAuditor(definitions, queues=[_worker_observation(policy="retention")], exchanges=[])
    omitted = ClusterAuditor(definitions, queues=[_worker_observation()], exchanges=[])
    explicit_null = ClusterAuditor(definitions, queues=[_worker_observation(policy=None)], exchanges=[])

    uncertain = possible.compare(omitted).effective_queue_settings
    assert uncertain.changed == ()
    assert uncertain.indeterminate
    assert [(row.setting, row.after.status) for row in uncertain.unavailable] == [
        ("dead_letter_exchange", ConfigurationStatus.UNKNOWN),
        ("message_ttl_ms", ConfigurationStatus.UNKNOWN),
    ]
    assert uncertain.unavailable[-1].after.uncertainties == (ConfigurationUncertainty.POLICY_SELECTION_NOT_CAPTURED,)

    removed = possible.compare(explicit_null).effective_queue_settings
    assert not removed.indeterminate
    assert [(row.setting, row.after.status, row.after.value) for row in removed.changed] == [
        ("dead_letter_exchange", ConfigurationStatus.UNSET, None),
        ("message_ttl_ms", ConfigurationStatus.UNSET, None),
    ]


def test_effective_settings_keep_opaque_routes_unavailable() -> None:
    capture = ClusterAuditor(
        _capture(
            rabbitmq_version="4.3.8",
            queues=[_queue("worker", _VHOST, **{"x-dead-letter-exchange": "[redacted 1]"})],
            bindings=[],
        )
    )
    outcome = capture.compare(capture).effective_queue_settings
    assert outcome.changed == ()
    (unavailable,) = outcome.unavailable
    assert unavailable.setting == "dead_letter_exchange"
    assert unavailable.before.status is unavailable.after.status is ConfigurationStatus.UNKNOWN
    assert unavailable.before.value is unavailable.after.value is None
    assert "[redacted 1]" not in repr(outcome)


@pytest.mark.parametrize("queue_type", ["classic", "quorum"])
def test_effective_settings_keep_conflicting_dead_letter_sources_unavailable(queue_type: str) -> None:
    definitions = _capture(
        rabbitmq_version="4.3.8",
        vhosts=[_vhost(_VHOST, queue_type)],
        queues=[_queue("worker", _VHOST)],
        bindings=[],
        policies=[
            _policy("retention", ".*", "queues", 10, vhost=_VHOST, definition={"dead-letter-exchange": "parking"})
        ],
    )

    def capture(effective_exchange: str) -> ClusterAuditor:
        observation = _observed_queue(
            "worker",
            _VHOST,
            type=queue_type,
            arguments={"x-queue-type": queue_type},
            policy="retention",
            operator_policy=None,
            effective_policy_definition={"dead-letter-exchange": effective_exchange},
        )
        return ClusterAuditor(definitions, queues=[observation], exchanges=[])

    before = capture("parking")
    after = capture("different")
    outcome = before.compare(after).effective_queue_settings
    assert outcome.changed == ()
    (row,) = outcome.unavailable
    assert row.setting == "dead_letter_exchange"
    assert row.before.value == "parking"
    assert row.after.status is ConfigurationStatus.UNKNOWN
    assert row.after.uncertainties == (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
    assert {item.value for item in row.after.evidence} == {"parking", "different"}
    assert not after.topology.edges
    assert before.compare(ClusterAuditor.from_topology(after.topology)).effective_queue_settings.unavailable == (row,)


@pytest.mark.parametrize(
    ("queue_type", "argument", "setting", "observed_values", "expected_values"),
    [
        ("classic", "x-max-length-bytes", "max_length_bytes", (1024, 2048), (1024, 2048)),
        ("quorum", "x-max-length-bytes", "max_length_bytes", (1024, 2048), (1024, 2048)),
        ("stream", "x-max-length-bytes", "stream_max_length_bytes", (1024, 2048), (1024, 2048)),
        ("classic", "x-message-ttl", "message_ttl_ms", (1000, 2000), (1000, 2000)),
        ("quorum", "x-message-ttl", "message_ttl_ms", (1000, 2000), (1000, 2000)),
        ("quorum", "x-expires", "queue_expiry_ms", (3000, 4000), (3000, 4000)),
        ("stream", "x-max-age", "stream_max_age_ms", ("1D", "2D"), (86_400_000, 172_800_000)),
    ],
)
def test_effective_settings_compare_observed_arguments_when_definition_map_is_omitted(
    queue_type: str,
    argument: str,
    setting: str,
    observed_values: tuple[int | str, int | str],
    expected_values: tuple[int, int],
) -> None:
    def capture(observed: int | str, *, declared_arguments: dict[str, object] | None = None) -> ClusterAuditor:
        queue = _queue("worker", _VHOST, **(declared_arguments or {}))
        if declared_arguments is None:
            del queue["arguments"]
        definitions = _capture(
            rabbitmq_version="4.3.8", vhosts=[_vhost(_VHOST, queue_type)], queues=[queue], bindings=[]
        )
        observation = _observed_queue(
            "worker",
            _VHOST,
            type=queue_type,
            policy=None,
            operator_policy=None,
            arguments={"x-queue-type": queue_type, argument: observed},
        )
        return ClusterAuditor(definitions, queues=[observation], exchanges=[])

    before_value, after_value = observed_values
    before, after = capture(before_value), capture(after_value)
    comparison = before.compare(after).effective_queue_settings
    (row,) = comparison.changed
    assert row.setting == setting
    assert (row.before.value, row.after.value) == expected_values
    assert (
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, argument, before_value)
        in row.before.evidence
    )
    assert (
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, argument, after_value) in row.after.evidence
    )
    assert all(item.setting != setting for item in comparison.unavailable)

    empty_before = capture(before_value, declared_arguments={})
    empty_after = capture(after_value, declared_arguments={})
    assert empty_before.compare(empty_after).effective_queue_settings.changed == ()
    (cleared,) = before.compare(empty_after).effective_queue_settings.changed
    assert cleared.setting == setting
    assert cleared.after.status is ConfigurationStatus.UNSET
    assert cleared.after.evidence == ()

    declared = capture(after_value, declared_arguments={argument: before_value})
    (override,) = after.compare(declared).effective_queue_settings.changed
    assert override.setting == setting
    assert override.after.value == expected_values[0]
    assert ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, argument, before_value) in override.after.evidence


def test_effective_settings_compare_dlx_names_confirmed_by_exchange_declarations() -> None:
    def capture(name: str) -> ClusterAuditor:
        return ClusterAuditor(
            _capture(
                rabbitmq_version="4.3.8",
                queues=[_queue("worker", _VHOST, **{"x-dead-letter-exchange": name})],
                bindings=[],
                exchanges=[_exchange(name, _VHOST)],
            )
        )

    comparison = capture("orders://parking").compare(capture("orders://archive")).effective_queue_settings
    (change,) = comparison.changed
    assert change.setting == "dead_letter_exchange"
    assert (change.before.value, change.after.value) == ("orders://parking", "orders://archive")
    assert not comparison.indeterminate


def test_missing_section_and_selectors_are_indeterminate() -> None:
    data = _capture().model_dump(by_alias=True, exclude_unset=True)
    del data["bindings"]
    del data["queues"][0]["arguments"]
    before = ClusterAuditor(_capture(), queues=[_worker_observation(policy=None)], exchanges=[])
    after = ClusterAuditor(ClusterDefinitionsResponse.model_validate(data), queues=[], exchanges=[])
    report = before.compare(after, routing_contracts=[_contract()])

    assert report.bindings.indeterminate
    assert report.bindings.evidence.after == (ComparisonGap.BINDINGS_NOT_CAPTURED,)
    assert report.bindings.removed == ()
    assert report.queues.attributes[0].indeterminate_fields == ("arguments",)
    assert report.policy_selections.indeterminate
    assert report.policy_selections.changed == ()
    assert any(
        row.before.status is PolicySelectionStatus.NO_SELECTION
        and row.after.status is PolicySelectionStatus.NOT_CAPTURED
        for row in report.policy_selections.unavailable
    )
    (routing,) = report.routing_contracts
    assert routing.before.verdict is RoutingVerdict.SATISFIED
    assert routing.after.verdict is RoutingVerdict.UNDETERMINED
    assert routing.after.gaps == (ComparisonGap.BINDINGS_NOT_CAPTURED,)


def test_shovel_transfer_settings_change_independently_of_uri_credentials() -> None:
    value = {
        "src-uri": "amqp://test:before@worker",
        "src-queue": "source",
        "dest-uri": "amqp://archive",
        "dest-queue": "target",
        "src-prefetch-count": 1000,
        "src-consumer-args": {"x-stream-offset": "first"},
        "dest-add-forward-headers": False,
    }
    row = {"component": "shovel", "vhost": _VHOST, "name": "archive", "value": value}
    before = ClusterAuditor(_capture(parameters=[row]))
    after = ClusterAuditor(
        _capture(
            parameters=[
                dict(
                    row,
                    value={
                        **value,
                        "src-uri": "amqp://test:after@worker",
                        "src-prefetch-count": 50,
                        "src-consumer-args": {"x-stream-offset": "next"},
                        "dest-add-forward-headers": True,
                        "reconnect-delay": 0.5,
                    },
                )
            ]
        )
    )

    comparison = before.compare(after).shovels
    (change,) = comparison.attributes
    assert change.identity == NodeId(_VHOST, "archive", NodeKind.SHOVEL, _CLUSTER)
    assert change.changed_fields == (
        "dest-add-forward-headers",
        "reconnect-delay",
        "src-consumer-args",
        "src-prefetch-count",
    )
    assert not comparison.indeterminate


def test_absent_arguments_suppress_only_the_ambiguous_binding_group() -> None:
    unknown = _binding("events", "worker", vhost=_VHOST)
    del unknown["arguments"]
    redacted = _binding("events", "archive", "opaque", vhost=_VHOST, arguments={"token": "example-secret"})
    before = ClusterAuditor(_capture(bindings=[_binding("events", "worker", vhost=_VHOST), redacted]))
    after = ClusterAuditor(_capture(bindings=[unknown, _binding("events", "archive", "new", vhost=_VHOST)]))

    report = compare_captures(before, after)

    assert report.bindings.indeterminate
    assert report.bindings.removed == ()
    assert [edge.routing_key for edge in report.bindings.added] == ["new"]


def test_missing_headers_arguments_affect_only_the_publication_that_uses_them() -> None:
    headers = _exchange("matching", _VHOST, "headers")
    direct = _exchange("events", _VHOST)
    main = _binding("events", "worker", vhost=_VHOST)
    known = _binding("matching", "worker", vhost=_VHOST)
    unknown = {field: value for field, value in known.items() if field != "arguments"}
    before = ClusterAuditor(_capture(exchanges=[direct, headers], bindings=[main, known]))
    after = ClusterAuditor(_capture(exchanges=[direct, headers], bindings=[main, unknown]))
    worker_contract = _contract(_CLUSTER)
    headers_contract = RoutingContract(
        "Header exchange reaches worker",
        NodeId(_VHOST, "matching", NodeKind.EXCHANGE, _CLUSTER),
        "",
        worker_contract.conditions,
    )

    contracts = [headers_contract, worker_contract]
    headers_result, direct_result = before.compare(after, routing_contracts=contracts).routing_contracts

    assert headers_result.before.verdict is RoutingVerdict.SATISFIED
    assert headers_result.after.verdict is RoutingVerdict.UNDETERMINED
    assert headers_result.after.result is not None
    assert headers_result.after.result.issues == (
        RoutingIssue(NodeId(_VHOST, "matching", NodeKind.EXCHANGE, _CLUSTER), RoutingUncertainty.INCOMPLETE_BINDING),
    )
    assert direct_result.before == direct_result.after
    for auditor, expected in (
        (before, (headers_result.before.result, direct_result.before.result)),
        (after, (headers_result.after.result, direct_result.after.result)),
    ):
        assert auditor.evaluate_routing_contracts(contracts) == expected
        rebuilt = ClusterAuditor.from_topology(auditor.topology)
        assert rebuilt.audit(routing_contracts=contracts).routing_contracts == expected


def test_supplemented_exchange_is_not_a_declaration_removal() -> None:
    before = ClusterAuditor(_capture(exchanges=[], bindings=[_binding("amq.direct", "worker", vhost=_VHOST)]))
    after = ClusterAuditor(_capture(exchanges=[], bindings=[]))
    assert before.topology.exchanges
    assert not after.topology.exchanges

    report = before.compare(after)

    assert not report.exchanges.removed
    assert report.bindings.removed[0].source.name == "amq.direct"


def test_different_projections_compare_only_the_shared_vhosts() -> None:
    before = ClusterAuditor(_capture(vhosts=[_vhost(_VHOST), _vhost("external")]))
    after = ClusterAuditor(_capture(bindings=[]))
    external = RoutingContract(
        "Outside projection",
        NodeId("external", "events", NodeKind.EXCHANGE),
        "",
        (RoutingCondition.exactly(set()),),
    )
    result = before.compare(after, after_vhosts={_VHOST}, routing_contracts=[_contract(), external])

    assert result.vhosts.removed == ()
    assert result.vhosts.indeterminate
    assert result.bindings.indeterminate
    assert len(result.bindings.removed) == 2
    assert result.routing_contracts[0].after.verdict is RoutingVerdict.VIOLATED
    assert result.routing_contracts[1].after.gaps == (ComparisonGap.OUTSIDE_SHARED_SCOPE,)


def test_missing_identity_needs_explicit_mapping_and_rebases_contract_results() -> None:
    before = ClusterAuditor(_capture(None))
    after = ClusterAuditor(_capture())
    with pytest.raises(TopologyAnalysisError, match="cluster_id mapping is required"):
        before.compare(after)
    with pytest.raises(TopologyAnalysisError, match="cluster_id mapping is required"):
        before.compare(before)
    with pytest.raises(TopologyAnalysisError, match="mapping conflicts"):
        before.compare(after, cluster_id="other")

    result = before.compare(after, cluster_id=_CLUSTER, routing_contracts=[_contract(_CLUSTER)])
    assert result.cluster_id == _CLUSTER
    assert result.bindings == BindingComparison()
    assert result.routing_contracts[0].before == result.routing_contracts[0].after
    assert before.cluster_id is None
    assert before.compare(before, cluster_id="caller-assigned", routing_contracts=[_contract()]).cluster_id == (
        "caller-assigned"
    )


@pytest.mark.parametrize("mapping", [None, _CLUSTER, "other"])
def test_conflicting_cluster_ids_are_rejected_even_with_mapping(mapping: str | None) -> None:
    before = ClusterAuditor(_capture())
    after = ClusterAuditor(_capture("rabbitmq-cluster-id-other"))
    with pytest.raises(TopologyAnalysisError, match="conflicting cluster IDs"):
        before.compare(after, cluster_id=mapping)


def test_auditor_comparison_rejects_conflicting_ids_in_one_definitions_export() -> None:
    auditor = ClusterAuditor(
        _capture(
            global_parameters=[
                {"name": "internal_cluster_id", "value": _CLUSTER},
                {"name": "internal_cluster_id", "value": "synthetic-other-id"},
            ],
        )
    )
    with pytest.raises(TopologyAnalysisError, match="definitions contain conflicting cluster IDs") as caught:
        compare_captures(auditor, auditor, cluster_id=_CLUSTER)
    assert "synthetic-other-id" not in str(caught.value)


def test_topology_only_and_later_wire_model_mutation() -> None:
    definitions = _capture()
    before = ClusterAuditor(definitions)
    after = ClusterAuditor.from_topology(before.topology)
    later = ClusterAuditor(_capture(bindings=[]))
    expected = before.compare(later, routing_contracts=[_contract()])
    definitions.bindings.clear()
    definitions.exchanges.clear()

    assert expected.bindings.removed
    assert before.compare(later, routing_contracts=[_contract()]) == expected
    result = before.compare(after, routing_contracts=[_contract()])
    assert result.exchanges.evidence.after == (ComparisonGap.DEFINITIONS_NOT_CAPTURED,)
    assert result.bindings.removed == ()
    assert result.routing_contracts[0].after.gaps == (ComparisonGap.DEFINITIONS_NOT_CAPTURED,)
