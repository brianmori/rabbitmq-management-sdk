"""Tests for policy evidence and policy-derived topology routes."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from tests.shared.parser_fixtures import (
    _binding,
    _exchange,
    _observed_queue,
    _operator_parameter,
    _policy,
    _policy_selections,
    _queue,
    _response,
    _shovel_param,
    _vhost,
)

from rabbitmq_management_sdk import ClusterAuditor, TopologyParseError
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ClusterDefinitionsResponse,
    ClusterExportParameter,
)
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
from rabbitmq_management_sdk.topology import ConfigurationStatus, ConfigurationUncertainty, DeadLetterCoverageStatus
from rabbitmq_management_sdk.topology.models import EdgeKind, NodeId, NodeKind
from rabbitmq_management_sdk.topology.parser import parse_cluster_topology

if TYPE_CHECKING:
    from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import OperatorPolicyParameterValue

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("queue_count", [0, 1, 8])
def test_operator_parameters_are_validated_once_per_parse(queue_count: int, monkeypatch: pytest.MonkeyPatch) -> None:
    definitions = _response(
        rabbitmq_version="4.3.8",
        vhosts=[_vhost("t"), _vhost("other")],
        queues=[_queue(str(index), "t") for index in range(queue_count)],
        parameters=[
            _operator_parameter("duplicate", definition={"max-length": 100}),
            _operator_parameter("duplicate", definition={"max-length": 100}),
            dict(_operator_parameter("malformed"), value=[]),
            _operator_parameter("exchange-only", apply_to="exchanges"),
            _operator_parameter("other-vhost", "other"),
            {"component": "federation-upstream-set", "vhost": "t", "name": "unrelated", "value": []},
        ],
    )
    original = ClusterExportParameter.as_operator_policy
    calls: list[int] = []

    def spy(parameter: ClusterExportParameter) -> OperatorPolicyParameterValue | None:
        calls.append(id(parameter))
        return original(parameter)

    with monkeypatch.context() as scoped:
        scoped.setattr(ClusterExportParameter, "as_operator_policy", spy)
        for _ in range(2):
            calls.clear()
            parse_cluster_topology(definitions)
            assert sorted(calls) == sorted(id(row) for row in definitions.parameters[:-1])


@pytest.mark.parametrize(
    "parameters",
    [
        [_operator_parameter("limit"), _operator_parameter("limit")],
        [_operator_parameter("limit"), dict(_operator_parameter("limit"), value=None)],
        [_operator_parameter("limit", apply_to="quorum_queues")],
        [_operator_parameter("limit", "other")],
        [],
    ],
    ids=["duplicate", "malformed-duplicate", "incompatible-scope", "other-vhost", "regular-only"],
)
def test_selected_operator_policy_requires_one_compatible_readable_row(parameters: list[dict[str, object]]) -> None:
    definitions = _response(
        rabbitmq_version="4.3.8",
        vhosts=[_vhost("t"), _vhost("other")],
        queues=[_queue("q", "t")],
        policies=[_policy("limit", ".*", "queues", 0)],
        parameters=parameters,
    )
    observed = _observed_queue(
        "q", "t", type="classic", arguments={"x-queue-type": "classic"}, policy="limit", operator_policy="limit"
    )
    with pytest.raises(TopologyParseError, match=r"Selected operator_policy 'limit'.*exactly one compatible"):
        parse_cluster_topology(definitions, observed_queues=[observed])


def test_operator_policy_candidates_respect_scope_and_vhost_before_counting_matches() -> None:
    definitions = _response(
        rabbitmq_version="4.3.8",
        vhosts=[_vhost("t"), _vhost("other")],
        queues=[_queue("classic", "t"), _queue("quorum", "t", **{"x-queue-type": "quorum"})],
        parameters=[
            _operator_parameter("limit", apply_to="quorum_queues", definition={"max-length": 10}),
            _operator_parameter("limit", apply_to="classic_queues", definition={"max-length": 100}),
            dict(_operator_parameter("limit", "other"), value=[]),
        ],
    )
    observed = [
        _observed_queue("classic", "t", type="classic", arguments={"x-queue-type": "classic"}, operator_policy="limit"),
        _observed_queue("quorum", "t", operator_policy="limit"),
    ]
    classic, quorum = ClusterAuditor(definitions, queues=observed, exchanges=[]).queue_limits()
    assert classic.configuration.max_length.value == 100
    assert quorum.configuration.max_length.value == 10


def test_empty_and_omitted_parameters_provide_different_operator_evidence() -> None:
    capture = {"rabbitmq_version": "4.3.8", "vhosts": [_vhost("t")], "queues": [_queue("q", "t")], "policies": []}
    omitted = ClusterDefinitionsResponse.model_validate(capture)
    empty = ClusterDefinitionsResponse.model_validate({**capture, "parameters": []})
    (missing_row,) = ClusterAuditor(omitted).queue_limits()
    (empty_row,) = ClusterAuditor(empty).queue_limits()
    assert missing_row.configuration.max_length.uncertainties == (
        ConfigurationUncertainty.OPERATOR_POLICY_DEFINITIONS_NOT_CAPTURED,
    )
    assert empty_row.configuration.max_length.status is ConfigurationStatus.UNSET


def _scoped_policy_response(
    *,
    apply_to: str,
    kind: NodeKind,
    queue_type: str | None,
) -> ClusterDefinitionsResponse:
    """Build one resource with a selected policy-derived route."""
    if kind == NodeKind.EXCHANGE:
        return _response(
            exchanges=[_exchange("resource", "t")],
            policies=[
                _policy(
                    "scoped-route",
                    ".*",
                    apply_to,
                    0,
                    definition={"alternate-exchange": "route-target"},
                )
            ],
        )
    return _response(
        queues=[_queue("resource", "t", **{"x-queue-type": queue_type})],
        policies=[
            _policy(
                "scoped-route",
                ".*",
                apply_to,
                0,
                definition={"dead-letter-exchange": "route-target"},
            )
        ],
    )


class TestPolicyApplyToScopes:
    @pytest.mark.parametrize(
        ("apply_to", "kind", "queue_type"),
        [
            ("all", NodeKind.QUEUE, "quorum"),
            ("all", NodeKind.EXCHANGE, None),
            ("queues", NodeKind.QUEUE, "classic"),
            ("classic_queues", NodeKind.QUEUE, "classic"),
            ("quorum_queues", NodeKind.QUEUE, "quorum"),
            ("exchanges", NodeKind.EXCHANGE, None),
        ],
    )
    def test_selected_policy_applies_to_a_compatible_resource(
        self,
        apply_to: str,
        kind: NodeKind,
        queue_type: str | None,
    ) -> None:
        topology = parse_cluster_topology(
            _scoped_policy_response(
                apply_to=apply_to,
                kind=kind,
                queue_type=queue_type,
            ),
            user_policy_selections=_policy_selections(
                vhost="t",
                name="resource",
                kind=kind,
                policy_name="scoped-route",
            ),
        )

        (edge,) = topology.edges
        assert edge.target.name == "route-target"

    def test_selected_stream_policy_does_not_create_a_dead_letter_route(self) -> None:
        response = _scoped_policy_response(apply_to="streams", kind=NodeKind.QUEUE, queue_type="stream")
        observed = _observed_queue(
            "resource", "t", type="stream", arguments={"x-queue-type": "stream"}, policy="scoped-route"
        )
        auditor = ClusterAuditor(response, queues=[observed], exchanges=[])

        assert not auditor.topology.edges
        (policy,) = auditor.policy_inventory().policies
        assert policy.selected_resources == (NodeId("t", "resource", NodeKind.QUEUE),)
        assert auditor.policy_exchange_references()[0].target.name == "route-target"

    @pytest.mark.parametrize(
        ("apply_to", "kind", "queue_type"),
        [
            ("queues", NodeKind.EXCHANGE, None),
            ("classic_queues", NodeKind.QUEUE, "quorum"),
            ("quorum_queues", NodeKind.QUEUE, "classic"),
            ("streams", NodeKind.QUEUE, "classic"),
            ("classic_queues", NodeKind.QUEUE, "stream"),
            ("exchanges", NodeKind.QUEUE, "classic"),
        ],
    )
    def test_selected_policy_rejects_an_incompatible_resource(
        self,
        apply_to: str,
        kind: NodeKind,
        queue_type: str | None,
    ) -> None:
        with pytest.raises(TopologyParseError, match="incompatible apply-to"):
            parse_cluster_topology(
                _scoped_policy_response(
                    apply_to=apply_to,
                    kind=kind,
                    queue_type=queue_type,
                ),
                user_policy_selections=_policy_selections(
                    vhost="t",
                    name="resource",
                    kind=kind,
                    policy_name="scoped-route",
                ),
            )

    def test_policies_do_not_create_routes_for_shovels(self) -> None:
        response = _response(
            parameters=[_shovel_param("resource", "t")],
            policies=[
                _policy(
                    "all-resources",
                    ".*",
                    "all",
                    0,
                    definition={"dead-letter-exchange": "route-target"},
                )
            ],
        )

        topology = parse_cluster_topology(response)

        assert len(topology.shovels) == 1
        assert topology.edges == frozenset()


class TestPolicySelectionEvidence:
    def test_broker_style_regex_is_not_evaluated_locally(self) -> None:
        response = _response(
            vhosts=[_vhost("v")],
            queues=[_queue("q", "v", **{"x-queue-type": "classic"})],
            policies=[
                _policy(
                    "p",
                    "(?<broker_style_name>q)",
                    "queues",
                    0,
                    vhost="v",
                    definition={"dead-letter-exchange": "dlx"},
                )
            ],
        )

        topology = parse_cluster_topology(
            response,
            user_policy_selections=_policy_selections(vhost="v", name="q", kind=NodeKind.QUEUE, policy_name="p"),
        )

        (edge,) = topology.edges
        assert edge.target.name == "dlx"

    def test_routing_relevant_policy_without_evidence_fails_closed(self) -> None:
        response = _response(
            queues=[_queue("q", "t", **{"x-queue-type": "classic"})],
            policies=[_policy("p", "q", "queues", 0, definition={"dead-letter-exchange": "dlx"})],
        )

        with pytest.raises(TopologyParseError, match="QueueResponse and ExchangeResponse"):
            parse_cluster_topology(response)

    def test_observed_absence_of_a_policy_prevents_a_policy_derived_route(self) -> None:
        response = _response(
            vhosts=[_vhost("t")],
            queues=[_queue("q", "t", **{"x-queue-type": "classic"})],
            policies=[_policy("p", "q", "queues", 0, definition={"dead-letter-exchange": "dlx"})],
        )

        topology = parse_cluster_topology(
            response,
            user_policy_selections=_policy_selections(vhost="t", name="q", kind=NodeKind.QUEUE, policy_name=None),
        )

        assert topology.edges == frozenset()

    def test_incompatible_observed_policy_reports_its_runtime_string_value(self) -> None:
        response = _response(
            vhosts=[_vhost("t")],
            queues=[_queue("q", "t", **{"x-queue-type": "classic"})],
            policies=[
                _policy(
                    "exchange-only",
                    ".*",
                    "exchanges",
                    0,
                    definition={"dead-letter-exchange": "dlx"},
                )
            ],
        )

        with pytest.raises(TopologyParseError, match="incompatible apply-to value 'exchanges'"):
            parse_cluster_topology(
                response,
                user_policy_selections=_policy_selections(
                    vhost="t",
                    name="q",
                    kind=NodeKind.QUEUE,
                    policy_name="exchange-only",
                ),
            )


class TestDeadLetterEdges:
    @pytest.mark.parametrize(
        ("arguments", "policies"),
        [
            pytest.param({"x-dead-letter-exchange": "retry", "x-dead-letter-routing-key": ""}, [], id="arguments"),
            pytest.param(
                {}, [_policy("retry", ".*", "queues", 1, definition={"dead-letter-exchange": "retry"})], id="policy"
            ),
        ],
    )
    def test_stream_cannot_republish_through_a_dead_letter_exchange(
        self, arguments: dict[str, object], policies: list[dict[str, object]]
    ) -> None:
        response = _response(
            vhosts=[_vhost("t", "stream")],
            queues=[_queue("history", "t", **arguments)],
            exchanges=[_exchange("retry", "t", "fanout")],
            bindings=[_binding("retry", "history", vhost="t")],
            policies=policies,
        )

        topology = parse_cluster_topology(response)
        (binding,) = topology.edges
        assert binding.kind is EdgeKind.BINDING
        auditor = ClusterAuditor.from_topology(topology)
        report = auditor.audit()
        (coverage,) = report.dead_letter_coverage
        assert coverage.status is DeadLetterCoverageStatus.NOT_APPLICABLE
        assert coverage.dead_letter_exchange is None
        assert coverage.routing_key is None
        assert report.exchange_routing_coverage[0].destinations == (binding.target,)
        assert not report.structural_cycles.cycles
        assert not report.message_loop_candidates.cycles
        assert auditor.message_loop_candidates() == report.message_loop_candidates

    @pytest.mark.parametrize("queue_type", ["classic", "quorum"])
    def test_ineligible_mixed_policy_does_not_require_a_dlx_selection(self, queue_type: str) -> None:
        settings = {"max-age": "1D", "dead-letter-exchange": "dlx", "max-length": 20}
        response = _response(
            rabbitmq_version="4.4.2",
            queues=[_queue("work", "t", **{"x-queue-type": queue_type})],
            policies=[_policy("mixed", ".*", "all", 0, definition=settings)],
        )
        topology = parse_cluster_topology(response)
        assert not topology.edges
        (limits,) = ClusterAuditor.from_topology(topology).queue_limits()
        assert limits.dead_letter_coverage.status is DeadLetterCoverageStatus.NO_DLX
        assert limits.configuration.max_length.status is ConfigurationStatus.UNSET

    def test_only_eligible_policies_require_selection_for_a_missing_routing_key(self) -> None:
        queue = _queue("work", "t", **{"x-queue-type": "classic", "x-dead-letter-exchange": "dlx"})
        mixed = _policy("mixed", ".*", "queues", 0, definition={"delivery-limit": 5, "dead-letter-routing-key": "a"})
        eligible = _policy("eligible", ".*", "queues", 1, definition={"dead-letter-routing-key": "b"})

        (edge,) = parse_cluster_topology(_response(queues=[queue], policies=[mixed])).edges
        assert edge.target.name == "dlx"
        assert edge.routing_key is None
        with pytest.raises(TopologyParseError, match=r"dead-letter routing key.*may apply \(eligible\)"):
            parse_cluster_topology(_response(queues=[queue], policies=[mixed, eligible]))

    def test_python_spellings_do_not_configure_a_dead_letter_route(self) -> None:
        response = _response(
            vhosts=[_vhost("t")],
            queues=[_queue("q", "t", dead_letter_exchange="ghost-dlx", dead_letter_routing_key="ghost-rk")],
        )

        assert parse_cluster_topology(response).edges == frozenset()

    @pytest.mark.parametrize(
        ("wire_arguments", "expected_dlx", "expected_routing_key"),
        [
            ({}, "policy-dlx", "policy-rk"),
            ({"x-dead-letter-exchange": "direct-dlx"}, "direct-dlx", "policy-rk"),
            ({"x-dead-letter-routing-key": ""}, "policy-dlx", ""),
            (
                {"x-dead-letter-exchange": "direct-dlx", "x-dead-letter-routing-key": ""},
                "direct-dlx",
                "",
            ),
        ],
    )
    def test_literal_python_keys_do_not_override_per_key_policy_resolution(
        self, wire_arguments: dict[str, object], expected_dlx: str, expected_routing_key: str
    ) -> None:
        response = _response(
            vhosts=[_vhost("t")],
            queues=[
                _queue(
                    "q",
                    "t",
                    dead_letter_exchange="ghost-dlx",
                    dead_letter_routing_key="ghost-rk",
                    **wire_arguments,
                )
            ],
            policies=[
                _policy(
                    "p",
                    ".*",
                    "queues",
                    0,
                    definition={"dead-letter-exchange": "policy-dlx", "dead-letter-routing-key": "policy-rk"},
                )
            ],
        )

        (edge,) = parse_cluster_topology(
            response,
            user_policy_selections=_policy_selections(vhost="t", name="q", kind=NodeKind.QUEUE, policy_name="p"),
        ).edges

        assert edge.target.name == expected_dlx
        assert edge.routing_key == expected_routing_key

    def test_argument_only(self) -> None:
        response = _response(
            queues=[
                _queue(
                    "q1",
                    "v",
                    **{
                        "x-queue-type": "classic",
                        "x-dead-letter-exchange": "dlx",
                        "x-dead-letter-routing-key": "rk",
                    },
                )
            ]
        )
        (edge,) = parse_cluster_topology(response).edges
        assert edge.target.name == "dlx"
        assert edge.routing_key == "rk"

    def test_no_dlx_declared_and_no_matching_policy_gives_no_edge(self) -> None:
        response = _response(queues=[_queue("q1", "v", **{"x-queue-type": "classic"})])
        assert parse_cluster_topology(response).edges == frozenset()

    def test_observed_policy_fallback_when_argument_absent(self) -> None:
        response = _response(
            queues=[_queue("orders.q", "t", **{"x-queue-type": "classic"})],
            policies=[
                _policy(
                    "orders-dlx",
                    "orders",
                    "queues",
                    10,
                    definition={"dead-letter-exchange": "orders.dlx", "dead-letter-routing-key": "failed"},
                )
            ],
        )
        (edge,) = parse_cluster_topology(
            response,
            user_policy_selections=_policy_selections(
                vhost="t", name="orders.q", kind=NodeKind.QUEUE, policy_name="orders-dlx"
            ),
        ).edges
        assert edge.target.name == "orders.dlx"
        assert edge.routing_key == "failed"

    def test_per_key_merge_argument_dlx_wins_but_policy_routing_key_fills_gap(self) -> None:
        """The subtle case: RabbitMQ's precedence is per-KEY, not
        per-resource -- a queue that sets its own DLX but not its own
        routing key can still borrow the routing key from policy."""
        response = _response(
            queues=[
                _queue(
                    "partial.q",
                    "t",
                    **{
                        "x-queue-type": "classic",
                        "x-dead-letter-exchange": "partial.dlx",
                    },
                )
            ],
            policies=[
                _policy(
                    "partial-dlx",
                    "partial",
                    "queues",
                    10,
                    definition={"dead-letter-exchange": "policy.dlx", "dead-letter-routing-key": "policy-rk"},
                )
            ],
        )
        (edge,) = parse_cluster_topology(
            response,
            user_policy_selections=_policy_selections(
                vhost="t", name="partial.q", kind=NodeKind.QUEUE, policy_name="partial-dlx"
            ),
        ).edges
        assert edge.target.name == "partial.dlx"  # argument wins
        assert edge.routing_key == "policy-rk"  # policy fills the gap

    @pytest.mark.parametrize(
        ("arguments_captured", "observed_arguments", "expected_dlx", "expected_key", "expected_sink"),
        [
            (False, {"x-dead-letter-exchange": "direct-dlx"}, "direct-dlx", "policy-rk", "direct-sink"),
            (
                False,
                {"x-dead-letter-exchange": "policy-dlx", "x-dead-letter-routing-key": ""},
                "policy-dlx",
                "",
                "direct-sink",
            ),
            (True, {"x-dead-letter-exchange": "direct-dlx"}, "policy-dlx", "policy-rk", "policy-sink"),
        ],
        ids=["observed-exchange", "observed-empty-key", "captured-empty-arguments"],
    )
    def test_dlx_direct_observation_fills_omitted_definition_arguments(
        self,
        arguments_captured: bool,
        observed_arguments: dict[str, str],
        expected_dlx: str,
        expected_key: str,
        expected_sink: str,
    ) -> None:
        work = _queue("work", "t")
        if not arguments_captured:
            del work["arguments"]
        response = _response(
            rabbit_version="4.3.8",
            vhosts=[_vhost("t", "quorum")],
            queues=[
                work,
                _queue("direct-sink", "t", **{"x-queue-type": "classic"}),
                _queue("policy-sink", "t", **{"x-queue-type": "classic"}),
            ],
            exchanges=[_exchange("direct-dlx", "t"), _exchange("policy-dlx", "t")],
            bindings=[
                _binding("direct-dlx", "direct-sink", "policy-rk", vhost="t"),
                _binding("policy-dlx", "direct-sink", "", vhost="t"),
                _binding("policy-dlx", "policy-sink", "policy-rk", vhost="t"),
            ],
            policies=[
                _policy(
                    "reroute",
                    "^work$",
                    "quorum_queues",
                    0,
                    definition={"dead-letter-exchange": "policy-dlx", "dead-letter-routing-key": "policy-rk"},
                )
            ],
        )
        observed = _observed_queue(
            "work", "t", policy="reroute", arguments={"x-queue-type": "quorum", **observed_arguments}
        )

        topology = parse_cluster_topology(
            response,
            observed_queues=[observed],
            user_policy_selections=_policy_selections(
                vhost="t", name="work", kind=NodeKind.QUEUE, policy_name="reroute"
            ),
        )

        (edge,) = (edge for edge in topology.edges if edge.kind == EdgeKind.DEAD_LETTER)
        assert edge.target == NodeId("t", expected_dlx, NodeKind.EXCHANGE)
        assert edge.routing_key == expected_key

        auditor = ClusterAuditor.from_topology(topology)
        coverage = next(item for item in auditor.dead_letter_coverage() if item.queue.id.name == "work")
        assert coverage.status == DeadLetterCoverageStatus.DESTINATION_POSSIBLE
        assert coverage.dead_letter_exchange == edge.target
        assert coverage.routing_key == expected_key
        assert coverage.destinations == (NodeId("t", expected_sink, NodeKind.QUEUE),)

    def test_catch_all_policy_without_dlx_key_does_not_leak_an_edge(self) -> None:
        response = _response(
            queues=[_queue("q1", "t", **{"x-queue-type": "classic"})],
            policies=[_policy("catch-all", ".*", "all", 0, definition={"max-length": 1000})],
        )
        assert parse_cluster_topology(response).edges == frozenset()

    def test_routing_relevant_policies_without_evidence_do_not_fabricate_a_dead_letter_route(self) -> None:
        response = _response(
            vhosts=[_vhost("t")],
            queues=[_queue("q1", "t", **{"x-queue-type": "classic"})],
            policies=[
                _policy("a", "q", "queues", 10, definition={"dead-letter-exchange": "a.dlx"}),
                _policy("b", "q", "queues", 10, definition={"dead-letter-exchange": "b.dlx"}),
            ],
        )

        with pytest.raises(TopologyParseError, match="QueueResponse and ExchangeResponse"):
            parse_cluster_topology(response)

    @pytest.mark.parametrize("queue_type", ["classic", "quorum"])
    def test_null_dead_letter_argument_leaves_route_unknown_without_policy_selection(self, queue_type: str) -> None:
        response = _response(
            vhosts=[_vhost("t", queue_type)],
            queues=[_queue("q1", "t", **{"x-dead-letter-exchange": None})],
            policies=[_policy("parking", "q", "queues", 10, definition={"dead-letter-exchange": "parking"})],
        )

        topology = parse_cluster_topology(response)
        (queue,) = topology.queues
        assert queue.dead_letter_route_unknown
        assert queue.unresolved_dead_letter_exchange is None
        assert not topology.edges

    def test_broker_selected_policy_resolves_a_conflicting_dead_letter_route(self) -> None:
        response = _response(
            vhosts=[_vhost("t")],
            queues=[_queue("q1", "t", **{"x-queue-type": "classic"})],
            policies=[
                _policy("a", "q", "queues", 10, definition={"dead-letter-exchange": "a.dlx"}),
                _policy("b", "q", "queues", 10, definition={"dead-letter-exchange": "b.dlx"}),
            ],
        )
        selections = {NodeId(vhost="t", name="q1", kind=NodeKind.QUEUE): "b"}

        (edge,) = parse_cluster_topology(response, user_policy_selections=selections).edges

        assert edge.target.name == "b.dlx"

    @pytest.mark.parametrize("arguments", [{}, {"x-dead-letter-exchange": None}])
    def test_unknown_broker_selected_policy_is_rejected(self, arguments: dict[str, object]) -> None:
        response = _response(
            vhosts=[_vhost("t")],
            queues=[_queue("q1", "t", **arguments)],
            policies=[
                _policy("a", "q", "queues", 10, definition={"dead-letter-exchange": "a.dlx"}),
                _policy("b", "q", "queues", 10, definition={"dead-letter-exchange": "b.dlx"}),
            ],
        )
        selections = {NodeId(vhost="t", name="q1", kind=NodeKind.QUEUE): "not-a-candidate"}

        with pytest.raises(TopologyParseError, match="does not identify exactly one policy"):
            parse_cluster_topology(response, user_policy_selections=selections)

    def test_observed_policy_is_used_even_when_policies_have_the_same_dead_letter_route(self) -> None:
        response = _response(
            queues=[_queue("q1", "t", **{"x-queue-type": "classic"})],
            policies=[
                _policy("a", "q", "queues", 10, definition={"dead-letter-exchange": "shared.dlx"}),
                _policy("b", "q", "queues", 10, definition={"dead-letter-exchange": "shared.dlx"}),
            ],
        )

        (edge,) = parse_cluster_topology(
            response,
            user_policy_selections=_policy_selections(vhost="t", name="q1", kind=NodeKind.QUEUE, policy_name="a"),
        ).edges
        assert edge.target.name == "shared.dlx"


class TestAlternateExchangeEdges:
    def test_python_spelling_does_not_configure_an_alternate_exchange(self) -> None:
        response = _response(exchanges=[_exchange("events", "t", alternate_exchange="ghost-ae")])

        assert parse_cluster_topology(response).edges == frozenset()

    @pytest.mark.parametrize("wire_arguments", [{}, {"alternate-exchange": "direct-ae"}])
    def test_literal_python_key_does_not_override_policy_resolution(self, wire_arguments: dict[str, object]) -> None:
        response = _response(
            exchanges=[_exchange("events", "t", type_="direct", alternate_exchange="ghost-ae", **wire_arguments)],
            policies=[_policy("p", ".*", "exchanges", 0, definition={"alternate-exchange": "policy-ae"})],
        )

        (edge,) = parse_cluster_topology(
            response,
            user_policy_selections=_policy_selections(
                vhost="t", name="events", kind=NodeKind.EXCHANGE, policy_name="p"
            ),
        ).edges

        assert edge.target.name == wire_arguments.get("alternate-exchange", "policy-ae")

    def test_argument_only(self) -> None:
        response = _response(exchanges=[_exchange("ex1", "v", **{"alternate-exchange": "ae"})])
        (edge,) = parse_cluster_topology(response).edges
        assert edge.target.name == "ae"
        assert edge.routing_key is None  # not applicable to this edge kind

    def test_observed_policy_fallback_when_argument_absent(self) -> None:
        response = _response(
            exchanges=[_exchange("ex1", "t")],
            policies=[_policy("ex-ae", "ex", "exchanges", 10, definition={"alternate-exchange": "ae.exchange"})],
        )
        (edge,) = parse_cluster_topology(
            response,
            user_policy_selections=_policy_selections(
                vhost="t", name="ex1", kind=NodeKind.EXCHANGE, policy_name="ex-ae"
            ),
        ).edges
        assert edge.target.name == "ae.exchange"

    def test_observed_only_exchange_contributes_its_policy_derived_edge(self) -> None:
        response = _response(
            vhosts=[_vhost("t")],
            exchanges=[_exchange("ae.exchange", "t")],
            policies=[
                _policy(
                    "predeclared-ae",
                    r"^amq\.topic$",
                    "exchanges",
                    10,
                    definition={"alternate-exchange": "ae.exchange"},
                )
            ],
        )
        observed_exchange = ExchangeResponse.model_validate(
            {**_exchange("amq.topic", "t", type_="topic"), "policy": "predeclared-ae"}
        )
        observed_target = ExchangeResponse.model_validate(_exchange("ae.exchange", "t"))

        topology = parse_cluster_topology(
            response,
            observed_exchanges=[observed_exchange, observed_target],
            user_policy_selections={
                NodeId(vhost="t", name="amq.topic", kind=NodeKind.EXCHANGE): "predeclared-ae",
                NodeId(vhost="t", name="ae.exchange", kind=NodeKind.EXCHANGE): None,
            },
        )

        (edge,) = topology.edges
        assert edge.kind == EdgeKind.ALTERNATE_EXCHANGE
        assert edge.source.name == "amq.topic"
        assert edge.target.name == "ae.exchange"
        assert edge.source in topology.all_node_ids

    def test_routing_relevant_policies_without_evidence_do_not_fabricate_an_alternate_exchange(self) -> None:
        response = _response(
            exchanges=[_exchange("ex1", "t")],
            policies=[
                _policy("a", "ex", "exchanges", 10, definition={"alternate-exchange": "a.ae"}),
                _policy("b", "ex", "exchanges", 10, definition={"alternate-exchange": "b.ae"}),
            ],
        )

        with pytest.raises(TopologyParseError, match="QueueResponse and ExchangeResponse"):
            parse_cluster_topology(response)

    def test_broker_selected_policy_resolves_a_conflicting_alternate_exchange(self) -> None:
        response = _response(
            exchanges=[_exchange("ex1", "t")],
            policies=[
                _policy("a", "ex", "exchanges", 10, definition={"alternate-exchange": "a.ae"}),
                _policy("b", "ex", "exchanges", 10, definition={"alternate-exchange": "b.ae"}),
            ],
        )
        selections = {NodeId(vhost="t", name="ex1", kind=NodeKind.EXCHANGE): "a"}

        (edge,) = parse_cluster_topology(response, user_policy_selections=selections).edges

        assert edge.target.name == "a.ae"
