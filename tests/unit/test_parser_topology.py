"""End-to-end tests for topology graph construction."""

import pickle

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

from rabbitmq_management_sdk import ClusterAuditor, DelayedRetryType
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import (
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    DeadLetterCoverageStatus,
    EdgeKind,
    NodeKind,
    QuorumPlacementDefault,
    VhostLimit,
    VhostLimitStatus,
)
from rabbitmq_management_sdk.topology.parser import parse_cluster_topology

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("argument", "regular", "operator", "effective", "expected"),
    [
        ("az", "region", "rack", {"member-placement-tag": "rack"}, "rack"),
        ("az", "[redacted]", "rack", {"member-placement-tag": "rack"}, "rack"),
        ("az", "region", None, {"member-placement-tag": "region"}, "region"),
        ("az", None, None, {}, "az"),
        (None, None, None, {}, "fallback"),
    ],
    ids=["operator", "operator-over-opaque-regular", "regular", "argument", "broker-default"],
)
def test_quorum_member_placement_tag_uses_broker_precedence(
    argument: str | None, regular: str | None, operator: str | None, effective: dict[str, str], expected: str
) -> None:
    arguments = {"x-queue-type": "quorum"}
    if argument is not None:
        arguments["x-member-placement-tag"] = argument
    definitions = _response(
        rabbitmq_version="4.4.2",
        queues=[_queue("work", "v", **arguments)],
        policies=[_policy("regular", "^unmatched$", "all", 1, vhost="v", definition={"member-placement-tag": regular})]
        if regular is not None
        else [],
        parameters=[
            {
                "component": "operator_policy",
                "vhost": "v",
                "name": "operator",
                "value": {
                    "pattern": "^unmatched$",
                    "priority": 1,
                    "apply-to": "queues",
                    "definition": {"member-placement-tag": operator},
                },
            }
        ]
        if operator is not None
        else [],
    )
    observation = _observed_queue(
        "work",
        "v",
        policy="regular" if regular is not None else None,
        operator_policy="operator" if operator is not None else None,
        effective_policy_definition=effective,
        arguments=arguments,
    )
    topology = parse_cluster_topology(
        definitions, observed_queues=[observation], quorum_placement_default=QuorumPlacementDefault("fallback")
    )
    (node,) = topology.queues
    tag = node.quorum_member_placement_tag
    assert tag is not None and tag.status is ConfigurationStatus.KNOWN and tag.value == expected
    evidence = {
        ConfigurationEvidence(ConfigurationSource.BROKER_DEFAULT, "quorum_queue_member_placement_tag", "fallback")
    }
    if argument is not None:
        evidence.update(
            [
                ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-member-placement-tag", argument),
                ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-member-placement-tag", argument),
            ]
        )
    if regular is not None:
        evidence.add(
            ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "member-placement-tag", regular, "regular")
        )
    if operator is not None:
        evidence.add(
            ConfigurationEvidence(ConfigurationSource.OPERATOR_POLICY, "member-placement-tag", operator, "operator")
        )
    if effective:
        evidence.add(
            ConfigurationEvidence(
                ConfigurationSource.EFFECTIVE_POLICY, "member-placement-tag", effective["member-placement-tag"]
            )
        )
    assert set(tag.evidence) == evidence
    assert node.replication_factor is None and topology.edges == frozenset()


@pytest.mark.parametrize(
    ("effective", "status", "reason", "expected"),
    [
        ({"member-placement-tag": "region"}, ConfigurationStatus.KNOWN, None, "region"),
        (
            {"member-placement-tag": "contradiction"},
            ConfigurationStatus.UNKNOWN,
            ConfigurationUncertainty.CONFLICTING_EVIDENCE,
            None,
        ),
        (None, ConfigurationStatus.UNKNOWN, ConfigurationUncertainty.CAPTURED_NULL, None),
        (
            {"member-placement-tag": None},
            ConfigurationStatus.UNKNOWN,
            ConfigurationUncertainty.CONFLICTING_EVIDENCE,
            None,
        ),
    ],
)
def test_quorum_member_placement_tag_preserves_effective_policy_evidence(
    effective: dict[str, str | None] | None,
    status: ConfigurationStatus,
    reason: ConfigurationUncertainty | None,
    expected: str | None,
) -> None:
    definitions = _response(
        rabbitmq_version="4.4.2",
        queues=[_queue("work", "v", **{"x-queue-type": "quorum", "x-member-placement-tag": "az"})],
        policies=[_policy("regular", "^work$", "queues", 1, vhost="v", definition={"member-placement-tag": "region"})],
    )
    observation = _observed_queue(
        "work", "v", policy="regular", operator_policy=None, effective_policy_definition=effective
    )
    (node,) = parse_cluster_topology(definitions, observed_queues=[observation]).queues
    tag = node.quorum_member_placement_tag
    assert tag is not None and tag.status is status and tag.value == expected
    if reason is not None:
        assert reason in tag.uncertainties
    assert (
        ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "member-placement-tag", "region", "regular")
        in tag.evidence
    )
    assert (
        ConfigurationEvidence(
            ConfigurationSource.EFFECTIVE_POLICY, "member-placement-tag", (effective or {}).get("member-placement-tag")
        )
        in tag.evidence
    )


@pytest.mark.parametrize("operator", [False, True], ids=["regular", "operator"])
@pytest.mark.parametrize("value", [None, "", "[redacted 1]"])
@pytest.mark.parametrize("effective", [{}, {"member-placement-tag": "rack"}])
def test_effective_view_cannot_erase_invalid_selected_placement_tag(
    operator: bool, value: str | None, effective: dict[str, str]
) -> None:
    definition: dict[str, object] = {"member-placement-tag": value}
    definitions = _response(
        rabbitmq_version="4.4.2",
        queues=[_queue("q", "t", **{"x-queue-type": "quorum", "x-member-placement-tag": "az"})],
        policies=[] if operator else [_policy("selected", "^q$", "queues", 1, definition=definition)],
        parameters=[_operator_parameter("selected", definition=definition)] if operator else [],
    )
    observed = _observed_queue(
        "q",
        "t",
        policy=None if operator else "selected",
        operator_policy="selected" if operator else None,
        effective_policy_definition=effective,
    )
    (node,) = parse_cluster_topology(definitions, observed_queues=[observed]).queues
    tag = node.quorum_member_placement_tag
    assert tag is not None and tag.status is ConfigurationStatus.UNKNOWN
    reason = ConfigurationUncertainty.CAPTURED_NULL if value is None else ConfigurationUncertainty.INVALID_VALUE
    assert reason in tag.uncertainties
    source = ConfigurationSource.OPERATOR_POLICY if operator else ConfigurationSource.REGULAR_POLICY
    assert ConfigurationEvidence(source, "member-placement-tag", value, "selected") in tag.evidence
    if effective:
        assert (
            ConfigurationEvidence(ConfigurationSource.EFFECTIVE_POLICY, "member-placement-tag", "rack") in tag.evidence
        )


def test_credential_like_placement_text_is_masked_in_every_configuration_source() -> None:
    value = "token=synthetic-marker"
    arguments = {"x-queue-type": "quorum", "x-member-placement-tag": value}
    policy: dict[str, object] = {"member-placement-tag": value}
    definitions = _response(
        rabbitmq_version="4.4.2",
        queues=[_queue("q", "t", **arguments)],
        policies=[_policy("p", "^q$", "queues", 1, definition=policy)],
        parameters=[_operator_parameter("op", definition=policy)],
    )
    observed = _observed_queue(
        "q",
        "t",
        arguments=arguments,
        policy="p",
        operator_policy="op",
        effective_policy_definition=policy,
    )
    auditor = ClusterAuditor(
        definitions, queues=[observed], exchanges=[], quorum_placement_default=QuorumPlacementDefault(value)
    )
    report = auditor.audit()
    tag = report.quorum_resilience.queues[0].member_placement_tag
    assert tag.status is ConfigurationStatus.UNKNOWN and ConfigurationUncertainty.INVALID_VALUE in tag.uncertainties
    assert {item.source for item in tag.evidence} == set(ConfigurationSource) - {ConfigurationSource.DERIVED}
    assert {item.value for item in tag.evidence} == {"[redacted]"}
    for result in (report, auditor.topology):
        assert "synthetic-marker" not in repr(result)
        assert b"synthetic-marker" not in pickle.dumps(result)


def test_quorum_tag_uses_effective_view_without_policy_selection_but_never_guesses_selection() -> None:
    definitions = _response(
        rabbitmq_version="4.4.2",
        queues=[_queue("q", "v", **{"x-queue-type": "quorum", "x-member-placement-tag": "az"})],
        policies=[_policy("potential", "^q$", "queues", 1, vhost="v", definition={"member-placement-tag": "region"})],
    )
    (unknown,) = parse_cluster_topology(definitions).queues
    assert unknown.quorum_member_placement_tag is not None
    assert ConfigurationUncertainty.POLICY_SELECTION_NOT_CAPTURED in unknown.quorum_member_placement_tag.uncertainties
    (resolved,) = parse_cluster_topology(
        definitions,
        observed_queues=[
            _observed_queue("q", "v", effective_policy_definition={"member-placement-tag": "region"}),
        ],
    ).queues
    tag = resolved.quorum_member_placement_tag
    assert tag is not None and tag.value == "region"
    assert ConfigurationEvidence(ConfigurationSource.EFFECTIVE_POLICY, "member-placement-tag", "region") in tag.evidence


@pytest.mark.parametrize("version", ["4.2.9", "4.3.9", "4.4.2", "5.0.0", None])
def test_quorum_placement_version_and_default_evidence_are_independent(version: str | None) -> None:
    definitions = _response(
        rabbitmq_version=version,
        queues=[_queue("q", "v", **{"x-queue-type": "quorum"})],
        global_parameters=[{"name": "quorum_queue_member_placement_tag", "value": "runtime-parameter"}],
    )
    (node,) = parse_cluster_topology(definitions).queues
    tag = node.quorum_member_placement_tag
    assert tag is not None and tag.value is None and tag.evidence == ()
    if version in ("4.2.9", "4.3.9"):
        assert tag.status is ConfigurationStatus.NOT_APPLICABLE
    else:
        assert tag.status is ConfigurationStatus.UNKNOWN
        assert ConfigurationUncertainty.BROKER_DEFAULT_NOT_CAPTURED in tag.uncertainties
    if version == "4.4.2":
        (captured,) = parse_cluster_topology(definitions, quorum_placement_default=QuorumPlacementDefault(None)).queues
        tag = captured.quorum_member_placement_tag
        assert tag is not None and tag.status is ConfigurationStatus.UNSET
        assert tag.evidence == (
            ConfigurationEvidence(ConfigurationSource.BROKER_DEFAULT, "quorum_queue_member_placement_tag", None),
        )


def test_quorum_member_placement_tag_retains_conflicting_argument_sources() -> None:
    definitions = _response(
        rabbitmq_version="4.4.2",
        queues=[_queue("q", "v", **{"x-queue-type": "quorum", "x-member-placement-tag": "declared"})],
    )
    (node,) = parse_cluster_topology(
        definitions,
        observed_queues=[
            _observed_queue("q", "v", arguments={"x-queue-type": "quorum", "x-member-placement-tag": "read-back"}),
        ],
    ).queues
    tag = node.quorum_member_placement_tag
    assert tag is not None and tag.status is ConfigurationStatus.UNKNOWN
    assert ConfigurationUncertainty.CONFLICTING_EVIDENCE in tag.uncertainties
    assert set(tag.evidence) == {
        ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-member-placement-tag", "declared"),
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-member-placement-tag", "read-back"),
    }


@pytest.mark.parametrize("version", ["4.2.9", "4.3.9"])
def test_legacy_placement_tag_echo_is_evidence_without_placement_support(version: str) -> None:
    arguments = {"x-queue-type": "quorum", "x-member-placement-tag": "az"}
    definitions = _response(rabbitmq_version=version, queues=[_queue("q", "v", **arguments)])
    (node,) = parse_cluster_topology(
        definitions, observed_queues=[_observed_queue("q", "v", arguments=arguments)]
    ).queues
    tag = node.quorum_member_placement_tag
    assert tag is not None and tag.status is ConfigurationStatus.NOT_APPLICABLE and tag.value is None
    assert ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-member-placement-tag", "az") in tag.evidence


@pytest.mark.parametrize("retry_type", list(DelayedRetryType))
@pytest.mark.parametrize("source", ["arguments", "policy"])
@pytest.mark.parametrize("has_dlx", [False, True], ids=["no-dlx", "dlx-cycle"])
@pytest.mark.parametrize("version", ["4.3.8", "4.4.2"])
def test_quorum_retry_and_timeouts_preserve_routes_and_cycle_findings(
    retry_type: DelayedRetryType, source: str, has_dlx: bool, version: str
) -> None:
    route_settings: dict[str, object] = (
        {"dead-letter-exchange": "retry", "dead-letter-routing-key": "work"} if has_dlx else {}
    )
    arguments: dict[str, object] = {"x-queue-type": "quorum", "x-delivery-limit": 1}
    if source == "arguments":
        arguments.update({f"x-{key}": value for key, value in route_settings.items()})
    baseline = _response(
        rabbit_version=version,
        vhosts=[_vhost("v")],
        queues=[_queue("work", "v", **arguments)],
        exchanges=[_exchange("retry", "v")] if has_dlx else [],
        bindings=[_binding("retry", "work", "work", vhost="v")] if has_dlx else [],
        policies=[_policy("retry", "^work$", "quorum_queues", 1, vhost="v", definition=route_settings)]
        if source == "policy"
        else [],
    )
    selections = _policy_selections(
        vhost="v", name="work", kind=NodeKind.QUEUE, policy_name="retry" if source == "policy" else None
    )
    settings = {
        "delayed-retry-type": retry_type.value,
        "delayed-retry-min": 1000,
        "delayed-retry-max": 30_000,
        "consumer-timeout": 120_000,
        "consumer-disconnected-timeout": 60_000,
    }
    configured = baseline.model_dump(by_alias=True)
    if source == "arguments":
        configured["queues"][0]["arguments"].update({f"x-{key}": value for key, value in settings.items()})
    else:
        configured["policies"][0]["definition"].update(settings)
    baseline_topology = parse_cluster_topology(baseline, user_policy_selections=selections)
    topology = parse_cluster_topology(
        ClusterDefinitionsResponse.model_validate(configured), user_policy_selections=selections
    )

    assert topology.all_node_ids == baseline_topology.all_node_ids
    assert topology.edges == baseline_topology.edges
    assert topology.queues != baseline_topology.queues
    report = ClusterAuditor.from_topology(topology).audit()
    baseline_report = ClusterAuditor.from_topology(baseline_topology).audit()
    assert report.structural_cycles == baseline_report.structural_cycles
    assert report.message_loop_candidates == baseline_report.message_loop_candidates
    assert [(item.queue.id, item.status, item.destinations) for item in report.dead_letter_coverage] == [
        (item.queue.id, item.status, item.destinations) for item in baseline_report.dead_letter_coverage
    ]
    assert not report.dangling_edges
    if has_dlx:
        # Neither backoff nor a finite delivery limit proves that repetition stops.
        assert {(edge.source.name, edge.target.name, edge.kind, edge.routing_key) for edge in topology.edges} == {
            ("work", "retry", EdgeKind.DEAD_LETTER, "work"),
            ("retry", "work", EdgeKind.BINDING, "work"),
        }
        assert len(report.structural_cycles.cycles) == 1
        assert report.message_loop_candidates == report.structural_cycles
        assert len(report.message_loop_candidates.cycles[0]) == 2
        assert report.dead_letter_coverage[0].status == DeadLetterCoverageStatus.DESTINATION_POSSIBLE
        assert report.dead_letter_coverage[0].destinations == (next(iter(topology.queues)).id,)
    else:
        # Consumer redelivery is not represented as a queue self-edge.
        assert not topology.edges
        assert not report.structural_cycles.cycles
        assert not report.message_loop_candidates.cycles
        assert report.dead_letter_coverage[0].status == DeadLetterCoverageStatus.NO_DLX


class TestParseClusterTopologyEndToEnd:
    def test_cleared_vhost_limits_do_not_become_shovel_routes(self) -> None:
        response = _response(
            vhosts=[_vhost("v")],
            queues=[_queue("q", "v", **{"x-queue-type": "classic"})],
            parameters=[
                {"component": "vhost-limits", "vhost": "v", "name": "limits", "value": []},
                {
                    "component": "federation-upstream-set",
                    "vhost": "v",
                    "name": "regions",
                    "value": [{"upstream": "east"}, {"upstream": "west"}],
                },
            ],
        )

        topology = parse_cluster_topology(response)

        assert len(topology.queues) == 1
        assert not topology.shovels
        assert not topology.edges
        assert response.parameters[0].value == []
        assert response.parameters[1].value == [{"upstream": "east"}, {"upstream": "west"}]
        (row,) = topology.vhost_permissions.vhosts
        assert row.max_connections == row.max_queues == VhostLimit(VhostLimitStatus.CLEARED)

    @pytest.mark.parametrize(
        ("wire_value", "status", "value"),
        [
            ({}, VhostLimitStatus.CLEARED, None),
            ({"max-queues": 7}, VhostLimitStatus.CAPPED, 7),
            ({"max-queues": 0}, VhostLimitStatus.BLOCKED, 0),
            ({"max-queues": -20}, VhostLimitStatus.UNLIMITED, -20),
            ({"max-connections": 80}, VhostLimitStatus.UNSET, None),
            ({"max-queues": None}, VhostLimitStatus.UNAVAILABLE, None),
            ({"max-queues": True}, VhostLimitStatus.UNAVAILABLE, None),
            ({"max-queues": "100"}, VhostLimitStatus.UNAVAILABLE, None),
            ({"max-queues": 1.0}, VhostLimitStatus.UNAVAILABLE, None),
            (None, VhostLimitStatus.UNAVAILABLE, None),
            ([["max-queues", 7]], VhostLimitStatus.UNAVAILABLE, None),
        ],
    )
    def test_vhost_limit_wire_values(self, wire_value: object, status: VhostLimitStatus, value: int | None) -> None:
        topology = parse_cluster_topology(
            _response(parameters=[{"component": "vhost-limits", "name": "limits", "vhost": "v", "value": wire_value}])
        )

        (row,) = topology.vhost_permissions.vhosts
        assert row.vhost == "v"
        assert not topology.vhosts
        assert row.max_queues == VhostLimit(status, value)

    def test_limit_runtime_scope_and_conflicts(self) -> None:
        matching = {"component": "vhost-limits", "name": "limits", "vhost": "v"}
        parameters = [
            {**matching, "value": {"max-queues": 7, "max-connections": 80}},
            {**matching, "value": {"max-queues": 9, "max-connections": 80}},
            {**matching, "name": "unrelated", "value": {"max-connections": 1}},
            {**matching, "component": "user-limits", "value": {"max-connections": 2}},
        ]
        vhosts = [{**_vhost("v"), "limits": {"max-queues": 3, "max-connections": -1}}]
        topology = parse_cluster_topology(_response(vhosts=vhosts, parameters=parameters))
        reversed_topology = parse_cluster_topology(_response(vhosts=vhosts, parameters=parameters[::-1]))

        assert topology.vhost_permissions == reversed_topology.vhost_permissions
        (row,) = topology.vhost_permissions.vhosts
        assert row.max_queues == VhostLimit(VhostLimitStatus.UNAVAILABLE)
        assert row.max_connections == VhostLimit(VhostLimitStatus.CAPPED, 80)

    def test_uses_embedded_vhost_limits_as_fallback_evidence(self) -> None:
        topology = parse_cluster_topology(
            ClusterDefinitionsResponse.model_validate(
                {
                    "rabbitmq_version": "4.3.8",
                    "vhosts": [
                        {"name": "empty", "limits": {}},
                        {"name": "limited", "limits": {"max-queues": 0, "max-connections": -1}},
                        {"name": "unknown"},
                    ],
                }
            )
        )

        empty, limited, unknown = topology.vhost_permissions.vhosts
        assert empty.max_queues == empty.max_connections == VhostLimit(VhostLimitStatus.UNSET)
        assert limited.max_queues == VhostLimit(VhostLimitStatus.BLOCKED, 0)
        assert limited.max_connections == VhostLimit(VhostLimitStatus.UNLIMITED, -1)
        assert unknown.max_queues == unknown.max_connections == VhostLimit(VhostLimitStatus.UNAVAILABLE)

    def test_scopes_node_identity_to_internal_cluster_id_and_keeps_label_separate(self) -> None:
        response = _response(
            original_cluster_name="name-recorded-by-the-export",
            global_parameters=[
                {"name": "internal_cluster_id", "value": "rabbitmq-cluster-id-primary"},
                {"name": "cluster_name", "value": "broker-provided-name"},
            ],
            queues=[_queue("orders", "v", **{"x-queue-type": "classic"})],
        )

        topology = parse_cluster_topology(response, cluster_label="production-eu-west-1")
        (queue,) = topology.queues

        assert topology.cluster_id == "rabbitmq-cluster-id-primary"
        assert topology.cluster_name == "broker-provided-name"
        assert topology.cluster_label == "production-eu-west-1"
        assert queue.id.cluster_id == topology.cluster_id
        assert str(queue.id) == "queue:rabbitmq-cluster-id-primary:[v]/orders"

    def test_uses_export_cluster_name_as_default_label_without_using_it_as_identity(self) -> None:
        response = _response(
            global_parameters=[
                {"name": "internal_cluster_id", "value": "rabbitmq-cluster-id-primary"},
                {"name": "cluster_name", "value": "broker-provided-name"},
            ],
            exchanges=[_exchange("orders", "v")],
        )

        topology = parse_cluster_topology(response)
        (exchange,) = topology.exchanges

        assert topology.cluster_name == "broker-provided-name"
        assert topology.cluster_label == "broker-provided-name"
        assert exchange.id.cluster_id == "rabbitmq-cluster-id-primary"

    def test_falls_back_to_original_cluster_name_when_global_parameter_is_absent(self) -> None:
        topology = parse_cluster_topology(
            _response(
                original_cluster_name="name-recorded-by-the-export",
                exchanges=[_exchange("orders", "v")],
            )
        )

        assert topology.cluster_name == "name-recorded-by-the-export"
        assert topology.cluster_label == "name-recorded-by-the-export"

    def test_combines_all_edge_kinds_with_no_dangling_edges(self) -> None:
        response = _response(
            vhosts=[_vhost("v")],
            queues=[
                _queue("q1", "v", **{"x-dead-letter-exchange": "dlx"}),
            ],
            exchanges=[
                _exchange("dlx", "v"),
                _exchange("src.ex", "v"),
                _exchange("ae", "v"),
                _exchange("with-ae", "v", **{"alternate-exchange": "ae"}),
            ],
            bindings=[
                {
                    "source": "src.ex",
                    "vhost": "v",
                    "destination": "q1",
                    "destination_type": "queue",
                    "routing_key": "rk",
                    "arguments": {},
                }
            ],
            parameters=[
                _shovel_param(
                    "shovel1",
                    "v",
                    **{
                        "src-protocol": "amqp091",
                        "src-uri": "amqp:///v",
                        "src-queue": "q1",
                        "dest-protocol": "amqp091",
                        "dest-uri": "amqp:///v",
                        "dest-queue": "q1",
                    },
                )
            ],
        )
        topo = parse_cluster_topology(response)

        by_kind: dict[EdgeKind, int] = {}
        for e in topo.edges:
            by_kind.setdefault(e.kind, 0)
            by_kind[e.kind] += 1

        assert by_kind[EdgeKind.BINDING] == 1
        assert by_kind[EdgeKind.DEAD_LETTER] == 1
        assert by_kind[EdgeKind.ALTERNATE_EXCHANGE] == 1
        assert by_kind[EdgeKind.SHOVEL] == 2
        assert topo.dangling_edges() == frozenset()
        assert len(topo.nodes) == len(topo.exchanges) + len(topo.queues) + len(topo.shovels)

    def test_dangling_edge_is_detected_not_silently_dropped(self) -> None:
        """A queue's DLX naming an exchange that was never created --
        RabbitMQ allows this at declare time; messages silently vanish
        until someone notices. Should show up, not disappear."""
        response = _response(
            vhosts=[_vhost("v")],
            queues=[_queue("q1", "v", **{"x-dead-letter-exchange": "never-created", "x-queue-type": "classic"})],
        )
        topo = parse_cluster_topology(response)
        assert len(topo.dangling_edges()) == 1
        (dangling,) = topo.dangling_edges()
        assert dangling.target.name == "never-created"
