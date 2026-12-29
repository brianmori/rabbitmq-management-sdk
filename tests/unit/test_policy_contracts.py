"""Exercise policy predicates against captured selector and setting evidence."""

from __future__ import annotations

import pickle
from dataclasses import replace

import pytest
from tests.shared.parser_fixtures import _exchange, _observed_queue, _policy, _queue, _response, _vhost

from rabbitmq_management_sdk import ClusterAuditor, DeadLetterStrategy, DelayedRetryType, TopologyAnalysisError
from rabbitmq_management_sdk.topology import (
    ClusterTopology,
    ConfigurationEvidence,
    ConfigurationSource,
    ConfigurationStatus,
    ConfigurationUncertainty,
    ConfigurationValue,
    DeadLetterCoverageStatus,
    DeadLetterUncertainty,
    EdgeKind,
    ExchangeNode,
    NodeId,
    NodeKind,
    PolicyCondition,
    PolicyContract,
    PolicyId,
    PolicyKind,
    PolicySelection,
    PolicySelectionStatus,
    QueueLimitsConfiguration,
    QueueNode,
    QuorumDeliveryConfiguration,
    RoutingVerdict,
    TopologyEdge,
)

pytestmark = pytest.mark.unit

_CLUSTER = "captured-broker"
_WORKER = NodeId("v", "worker", NodeKind.QUEUE, _CLUSTER)
_REGULAR = PolicyId("v", "budget", PolicyKind.REGULAR, _CLUSTER)
_OPERATOR = replace(_REGULAR, kind=PolicyKind.OPERATOR)
_PARKING = NodeId("v", "parking", NodeKind.EXCHANGE, _CLUSTER)


def _quorum_auditor(version: str | None, **arguments: object) -> ClusterAuditor:
    return ClusterAuditor(
        _response(
            rabbitmq_version=version,
            global_parameters=[{"name": "internal_cluster_id", "value": _CLUSTER}],
            queues=[_queue("worker", "v", **{"x-queue-type": "quorum", **arguments})],
        )
    )


def test_quorum_contract_detects_unlimited_delivery_under_the_same_policy() -> None:
    def snapshot(limit: int, **observations: object) -> ClusterAuditor:
        return ClusterAuditor(
            _response(
                rabbitmq_version="4.4.2",
                global_parameters=[{"name": "internal_cluster_id", "value": _CLUSTER}],
                queues=[_queue("worker", "v", **{"x-queue-type": "quorum"})],
                policies=[_policy("budget", ".*", "quorum_queues", 1, vhost="v", definition={"delivery-limit": limit})],
            ),
            queues=[_observed_queue("worker", "v", policy="budget", operator_policy=None, **observations)],
            exchanges=[],
        )

    contract = PolicyContract(
        "finite deliveries",
        _WORKER,
        (PolicyCondition.selects_policy(_REGULAR), PolicyCondition.delivery_limit_at_most(5)),
    )
    before, after = snapshot(5), snapshot(-1)
    (comparison,) = before.compare(after, policy_contracts=[contract]).policy_contracts
    assert comparison.before.verdict is RoutingVerdict.SATISFIED
    assert comparison.after.verdict is RoutingVerdict.VIOLATED
    assert comparison.after.result is not None
    selection, limit = comparison.after.result.conditions
    assert selection.verdict is RoutingVerdict.SATISFIED
    assert limit.verdict is RoutingVerdict.VIOLATED
    assert limit.evidence == ConfigurationValue(
        -1,
        ConfigurationStatus.KNOWN,
        (ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "delivery-limit", -1, "budget"),),
        (),
    )
    conflicting = snapshot(5, effective_policy_definition={"delivery-limit": 1})
    (uncertain,) = conflicting.evaluate_policy_contracts([contract])
    assert uncertain.verdict is RoutingVerdict.UNDETERMINED
    evidence = uncertain.conditions[1].evidence
    assert isinstance(evidence, ConfigurationValue)
    assert evidence.uncertainties == (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
    assert {item.value for item in evidence.evidence} == {1, 5}


def test_quorum_contract_uses_effective_retry_and_strategy_after_fallback() -> None:
    auditor = _quorum_auditor(
        "4.3.9",
        **{
            "x-delayed-retry-type": "failed",
            "x-dead-letter-exchange": "parking",
            "x-dead-letter-strategy": "at-least-once",
            "x-consumer-timeout": 120_000,
            "x-consumer-disconnected-timeout": 60_000,
        },
    )
    contracts = (
        PolicyContract(
            "effective settings",
            _WORKER,
            (
                PolicyCondition.delayed_retry_type_is("disabled"),
                PolicyCondition.dead_letter_strategy_is("at-most-once"),
                PolicyCondition.consumer_timeout_at_most(120_000),
                PolicyCondition.delivery_limit_at_most(20),
            ),
        ),
        PolicyContract(
            "requested settings and tighter ceilings",
            _WORKER,
            (
                PolicyCondition.delayed_retry_type_is(DelayedRetryType.FAILED),
                PolicyCondition.dead_letter_strategy_is(DeadLetterStrategy.AT_LEAST_ONCE),
                PolicyCondition.consumer_timeout_at_most(119_999),
                PolicyCondition.delivery_limit_at_most(19),
            ),
        ),
    )
    passing, failing = auditor.evaluate_policy_contracts(contracts)
    assert passing.verdict is RoutingVerdict.SATISFIED
    assert all(row.verdict is RoutingVerdict.VIOLATED for row in failing.conditions)
    (queue,) = auditor.quorum_delivery_configuration()
    config = queue.configuration
    for result in (passing, failing):
        assert tuple(row.evidence for row in result.conditions) == (
            config.delayed_retry_type,
            config.effective_dead_letter_strategy,
            config.consumer_timeout,
            config.delivery_limit,
        )
    assert auditor.audit(policy_contracts=contracts).policy_contracts == (passing, failing)


def test_quorum_contract_accepts_zero_and_enabled_settings() -> None:
    auditor = _quorum_auditor(
        "4.4.2",
        **{
            "x-delivery-limit": 0,
            "x-consumer-timeout": 0,
            "x-delayed-retry-type": "returned",
            "x-delayed-retry-min": 500,
            "x-dead-letter-exchange": "",
            "x-dead-letter-strategy": "at-least-once",
            "x-overflow": "reject-publish",
        },
    )
    contract = PolicyContract(
        "delivery",
        _WORKER,
        (
            PolicyCondition.delivery_limit_at_most(0),
            PolicyCondition.consumer_timeout_at_most(0),
            PolicyCondition.delayed_retry_type_is("returned"),
            PolicyCondition.dead_letter_strategy_is("at-least-once"),
        ),
    )
    (result,) = auditor.evaluate_policy_contracts([contract])
    assert result.verdict is RoutingVerdict.SATISFIED


def test_quorum_contract_distinguishes_inapplicable_unknown_and_disabled() -> None:
    contract = PolicyContract(
        "queue settings",
        _WORKER,
        (
            PolicyCondition.delayed_retry_type_is("disabled"),
            PolicyCondition.consumer_timeout_at_most(120_000),
            PolicyCondition.dead_letter_strategy_is("disabled"),
        ),
    )
    before = _quorum_auditor("4.2.9", **{"x-consumer-timeout": 120_000})
    after = _quorum_auditor("4.3.9")
    (comparison,) = before.compare(after, policy_contracts=[contract]).policy_contracts
    assert comparison.before.verdict is RoutingVerdict.VIOLATED
    assert comparison.before.result is not None
    for row in comparison.before.result.conditions[:2]:
        assert row.verdict is RoutingVerdict.VIOLATED
        assert isinstance(row.evidence, ConfigurationValue)
        assert row.evidence.status is ConfigurationStatus.NOT_APPLICABLE
    assert comparison.after.verdict is RoutingVerdict.UNDETERMINED
    assert comparison.after.result is not None
    retry, timeout, strategy = comparison.after.result.conditions
    assert retry.verdict is strategy.verdict is RoutingVerdict.SATISFIED
    assert isinstance(timeout.evidence, ConfigurationValue)
    assert timeout.evidence.uncertainties == (ConfigurationUncertainty.BROKER_DEFAULT_NOT_CAPTURED,)
    (unversioned,) = _quorum_auditor(None).evaluate_policy_contracts([contract])
    assert all(row.verdict is RoutingVerdict.UNDETERMINED for row in unversioned.conditions)


@pytest.mark.parametrize("queue_type", ["classic", "stream", "quorum", "plugin"])
def test_quorum_contract_on_hand_built_nodes(queue_type: str) -> None:
    queue = QueueNode(_WORKER, queue_type, True)
    auditor = ClusterAuditor.from_topology(
        ClusterTopology(frozenset(), frozenset({queue}), frozenset(), frozenset(), cluster_id=_CLUSTER)
    )
    conditions = (
        PolicyCondition.delivery_limit_at_most(5),
        PolicyCondition.consumer_timeout_at_most(120_000),
        PolicyCondition.delayed_retry_type_is("disabled"),
        PolicyCondition.dead_letter_strategy_is("disabled"),
    )
    result, missing = auditor.evaluate_policy_contracts(
        [
            PolicyContract("worker", _WORKER, conditions),
            PolicyContract("missing", replace(_WORKER, name="absent"), conditions),
        ]
    )
    assert missing.verdict is RoutingVerdict.UNDETERMINED
    assert all(row.evidence is None for row in missing.conditions)
    for row in result.conditions:
        assert isinstance(row.evidence, ConfigurationValue)
        if queue_type in {"classic", "stream"}:
            assert row.verdict is RoutingVerdict.VIOLATED
            assert row.evidence.status is ConfigurationStatus.NOT_APPLICABLE
        else:
            assert row.verdict is RoutingVerdict.UNDETERMINED
            reason = (
                ConfigurationUncertainty.CONFIGURATION_NOT_CAPTURED
                if queue_type == "quorum"
                else ConfigurationUncertainty.UNSUPPORTED_QUEUE_TYPE
            )
            assert row.evidence.uncertainties == (reason,)


def test_policy_contracts_match_selected_names_and_effective_settings() -> None:
    definitions = _response(
        rabbitmq_version="4.3.8",
        global_parameters=[{"name": "internal_cluster_id", "value": _CLUSTER}],
        vhosts=[_vhost("v")],
        queues=[_queue("worker", "v", **{"x-max-length-bytes": 16_000, "x-dead-letter-exchange": ""})],
        policies=[
            _policy(
                "budget",
                "^worker$",
                "queues",
                1,
                vhost="v",
                definition={"max-length-bytes": 8_000, "dead-letter-exchange": "parking"},
            )
        ],
        parameters=[
            {
                "component": "operator_policy",
                "vhost": "v",
                "name": "budget",
                "value": {
                    "pattern": "^worker$",
                    "apply-to": "queues",
                    "priority": 1,
                    "definition": {"max-length-bytes": 4_000},
                },
            }
        ],
    )
    observation = _observed_queue(
        "worker", "v", type="classic", arguments={"x-queue-type": "classic"}, policy="budget", operator_policy="budget"
    )
    auditor = ClusterAuditor(definitions, queues=[observation], exchanges=[])
    contracts = [
        PolicyContract(
            "fits configured cap",
            _WORKER,
            (
                PolicyCondition.selects_policy(_REGULAR),
                PolicyCondition.selects_policy(_OPERATOR),
                PolicyCondition.byte_limit_at_most(4_000),
                PolicyCondition.dead_letter_exchange_is(replace(_PARKING, name="")),
            ),
        ),
        PolicyContract(
            "requires different settings",
            _WORKER,
            (
                PolicyCondition.selects_policy(replace(_REGULAR, name="other")),
                PolicyCondition.byte_limit_at_most(3_999),
                PolicyCondition.dead_letter_exchange_is(_PARKING),
            ),
        ),
    ]

    passing, failing = auditor.evaluate_policy_contracts(contracts)
    assert passing.contract is contracts[0] and failing.contract is contracts[1]
    assert passing.verdict == RoutingVerdict.SATISFIED
    assert failing.verdict == RoutingVerdict.VIOLATED
    assert all(row.verdict == RoutingVerdict.VIOLATED for row in failing.conditions)
    regular, operator, byte_limit, dlx = passing.conditions
    assert regular.evidence == PolicySelection(_WORKER, _REGULAR.kind, PolicySelectionStatus.SELECTED, "budget")
    assert operator.evidence == PolicySelection(_WORKER, _OPERATOR.kind, PolicySelectionStatus.SELECTED, "budget")
    assert isinstance(byte_limit.evidence, ConfigurationValue)
    assert byte_limit.evidence.value == 4_000
    assert {item.value for item in byte_limit.evidence.evidence} == {4_000, 8_000, 16_000}
    assert isinstance(dlx.evidence, ConfigurationValue)
    assert dlx.evidence.status == ConfigurationStatus.KNOWN
    assert dlx.evidence.value == ""

    assert auditor.audit().policy_contracts == ()
    assert auditor.audit(policy_contracts=contracts).policy_contracts == (passing, failing)
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert transferred.evaluate_policy_contracts(contracts) == pickle.loads(pickle.dumps((passing, failing)))


def test_policy_contracts_distinguish_unknown_absent_and_inapplicable_values() -> None:
    auditor = ClusterAuditor(
        _response(
            rabbitmq_version="4.2.9",
            global_parameters=[{"name": "internal_cluster_id", "value": _CLUSTER}],
            vhosts=[_vhost("v")],
            queues=[_queue("worker", "v"), _queue("stream", "v", **{"x-queue-type": "stream"})],
            policies=[
                _policy(
                    "budget",
                    "^worker$",
                    "classic_queues",
                    1,
                    vhost="v",
                    definition={"max-length-bytes": 8_000, "dead-letter-exchange": "parking"},
                )
            ],
        ),
        queues=[
            _observed_queue("worker", "v", type="classic", arguments={"x-queue-type": "classic"}, operator_policy=None),
            _observed_queue("transient", "v", policy="budget"),
        ],
        exchanges=[],
    )
    regular = PolicyCondition.selects_policy(_REGULAR)
    operator = PolicyCondition.selects_policy(_OPERATOR)
    byte_limit = PolicyCondition.byte_limit_at_most(8_000)
    dlx = PolicyCondition.dead_letter_exchange_is(_PARKING)
    contracts = (
        PolicyContract("missing worker evidence", _WORKER, (regular, byte_limit, dlx)),
        PolicyContract("explicit operator null", _WORKER, (regular, operator)),
        PolicyContract("observation only", replace(_WORKER, name="transient"), (regular, byte_limit)),
        PolicyContract("uncaptured resource", replace(_WORKER, name="absent"), (regular, byte_limit, dlx)),
        PolicyContract("stream setting absence", replace(_WORKER, name="stream"), (byte_limit, dlx)),
    )
    unknown, null, transient, absent, stream = auditor.evaluate_policy_contracts(contracts)

    assert unknown.verdict == RoutingVerdict.UNDETERMINED
    assert unknown.conditions[0].evidence == PolicySelection(_WORKER, _REGULAR.kind)
    assert isinstance(unknown.conditions[1].evidence, ConfigurationValue)
    assert unknown.conditions[1].evidence.uncertainties == (ConfigurationUncertainty.POLICY_SELECTION_NOT_CAPTURED,)
    assert isinstance(unknown.conditions[2].evidence, ConfigurationValue)
    assert unknown.conditions[2].evidence.status == ConfigurationStatus.UNKNOWN

    assert null.verdict == RoutingVerdict.VIOLATED
    assert null.conditions[1].evidence == PolicySelection(_WORKER, _OPERATOR.kind, PolicySelectionStatus.NO_SELECTION)
    assert transient.verdict == RoutingVerdict.UNDETERMINED
    assert transient.conditions[0].verdict == RoutingVerdict.SATISFIED
    assert transient.conditions[1].evidence is None
    assert absent.verdict == RoutingVerdict.UNDETERMINED
    assert all(row.evidence is None for row in absent.conditions)

    assert stream.verdict == RoutingVerdict.VIOLATED
    for row, status in zip(
        stream.conditions, (ConfigurationStatus.UNSET, ConfigurationStatus.NOT_APPLICABLE), strict=True
    ):
        assert isinstance(row.evidence, ConfigurationValue)
        assert row.evidence.status == status

    evaluated = (unknown, null, transient, absent, stream)
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    comparisons = auditor.compare(transferred, policy_contracts=contracts).policy_contracts
    for comparison, result in zip(comparisons, evaluated, strict=True):
        assert comparison.before.result == comparison.after.result == result
        assert comparison.before.gaps == comparison.after.gaps == ()


def test_policy_contract_keeps_opaque_targets_unavailable() -> None:
    auditor = ClusterAuditor(
        _response(
            vhosts=[_vhost("v")],
            queues=[_queue("worker", "v", **{"x-dead-letter-exchange": "[redacted 1]"})],
        )
    )
    target = replace(_PARKING, cluster_id=None)
    contract = PolicyContract(
        "requires parking", replace(_WORKER, cluster_id=None), (PolicyCondition.dead_letter_exchange_is(target),)
    )
    (result,) = auditor.evaluate_policy_contracts([contract])
    assert result.verdict == RoutingVerdict.UNDETERMINED
    assert "[redacted 1]" not in repr(result)


@pytest.mark.parametrize("queue_type", ["classic", "quorum"])
@pytest.mark.parametrize("has_direct_override", [False, True])
def test_policy_contract_checks_conflicting_dlx_evidence(queue_type: str, has_direct_override: bool) -> None:
    direct = {"x-dead-letter-exchange": "direct"} if has_direct_override else {}
    definitions = _response(
        rabbitmq_version="4.3.8",
        global_parameters=[{"name": "internal_cluster_id", "value": _CLUSTER}],
        vhosts=[_vhost("v", queue_type)],
        queues=[_queue("worker", "v", **direct)],
        policies=[_policy("budget", ".*", "queues", 1, vhost="v", definition={"dead-letter-exchange": "parking"})],
    )
    observed = _observed_queue(
        "worker",
        "v",
        type=queue_type,
        arguments={"x-queue-type": queue_type},
        policy="budget",
        operator_policy=None,
        effective_policy_definition={"dead-letter-exchange": "new-parking"},
    )
    auditor = ClusterAuditor(definitions, queues=[observed], exchanges=[])
    contract = PolicyContract(
        "requires parking",
        _WORKER,
        (
            PolicyCondition.dead_letter_exchange_is(
                replace(_PARKING, name="direct") if has_direct_override else _PARKING,
            ),
        ),
    )
    (result,) = auditor.evaluate_policy_contracts([contract])
    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert transferred.evaluate_policy_contracts([contract]) == (result,)
    state = result.conditions[0].evidence
    assert isinstance(state, ConfigurationValue)
    if has_direct_override:
        assert result.verdict == RoutingVerdict.SATISFIED
        assert state.value == "direct"
    else:
        assert result.verdict == RoutingVerdict.UNDETERMINED
        assert state.uncertainties == (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
        assert {item.value for item in state.evidence} == {"parking", "new-parking"}
        assert not auditor.topology.edges
        (coverage,) = auditor.dead_letter_coverage()
        assert coverage.status == DeadLetterCoverageStatus.UNDETERMINED
        assert coverage.issues[0].reason == DeadLetterUncertainty.CONFLICTING_ROUTES


@pytest.mark.parametrize("queue_type", ["classic", "quorum"])
@pytest.mark.parametrize(
    "argument_source", [ConfigurationSource.QUEUE_ARGUMENT, ConfigurationSource.OBSERVED_QUEUE_ARGUMENT]
)
@pytest.mark.parametrize(
    ("arguments", "target", "verdict"),
    [
        pytest.param({"x-dead-letter-exchange": None}, None, RoutingVerdict.UNDETERMINED, id="null"),
        pytest.param({}, "parking", RoutingVerdict.SATISFIED, id="omitted"),
        pytest.param({"x-dead-letter-exchange": "direct"}, "direct", RoutingVerdict.VIOLATED, id="direct"),
    ],
)
def test_dlx_contract_and_comparison_distinguish_null_from_omitted_arguments(
    queue_type: str,
    argument_source: ConfigurationSource,
    arguments: dict[str, object],
    target: str | None,
    verdict: RoutingVerdict,
) -> None:
    def capture(direct_arguments: dict[str, object]) -> ClusterAuditor:
        queue = _queue("worker", "v", **direct_arguments)
        observed_arguments: dict[str, object] = {"x-queue-type": queue_type}
        if argument_source is ConfigurationSource.OBSERVED_QUEUE_ARGUMENT:
            del queue["arguments"]
            observed_arguments = {**observed_arguments, **direct_arguments}
        definitions = _response(
            rabbitmq_version="4.3.8",
            global_parameters=[{"name": "internal_cluster_id", "value": _CLUSTER}],
            vhosts=[_vhost("v", queue_type)],
            queues=[queue],
            policies=[_policy("budget", ".*", "queues", 1, vhost="v", definition={"dead-letter-exchange": "parking"})],
        )
        observed = _observed_queue(
            "worker", "v", type=queue_type, arguments=observed_arguments, policy="budget", operator_policy=None
        )
        return ClusterAuditor(definitions, queues=[observed], exchanges=[])

    previous = capture({"x-dead-letter-exchange": "previous"})
    auditor = capture(arguments)
    contract = PolicyContract("requires parking", _WORKER, (PolicyCondition.dead_letter_exchange_is(_PARKING),))
    (result,) = auditor.evaluate_policy_contracts([contract])
    setting = result.conditions[0].evidence
    assert isinstance(setting, ConfigurationValue)
    assert result.verdict is verdict
    assert setting.value == target

    comparison = previous.compare(auditor).effective_queue_settings
    unavailable_dlx = tuple(row for row in comparison.unavailable if row.setting == "dead_letter_exchange")
    if target is None:
        assert setting.status is ConfigurationStatus.UNKNOWN
        assert setting.uncertainties == (ConfigurationUncertainty.CAPTURED_NULL,)
        assert ConfigurationEvidence(argument_source, "x-dead-letter-exchange", None) in setting.evidence
        assert (
            ConfigurationEvidence(ConfigurationSource.REGULAR_POLICY, "dead-letter-exchange", "parking", "budget")
            in setting.evidence
        )
        assert comparison.changed == ()
        (row,) = unavailable_dlx
        assert auditor.topology.edges == frozenset()
        (coverage,) = auditor.dead_letter_coverage()
        assert coverage.status is DeadLetterCoverageStatus.UNDETERMINED
        assert coverage.dead_letter_exchange is None
        assert coverage.issues[0].reason is DeadLetterUncertainty.DLX_ROUTE_NOT_CAPTURED

        # Topologies assembled before the fix can still contain the policy-derived edge.
        legacy_queue = replace(coverage.queue, dead_letter_route_unknown=False)
        legacy_topology = replace(
            auditor.topology,
            queues=frozenset({legacy_queue}),
            edges=frozenset({TopologyEdge(_WORKER, _PARKING, EdgeKind.DEAD_LETTER)}),
        )
        replay = ClusterAuditor.from_topology(legacy_topology)
        assert replay.evaluate_policy_contracts([contract]) == (result,)
        assert replay.dead_letter_coverage() == (replace(coverage, queue=legacy_queue),)
    else:
        assert setting.status is ConfigurationStatus.KNOWN
        assert unavailable_dlx == ()
        (row,) = comparison.changed
        (edge,) = auditor.topology.edges
        assert edge.target == replace(_PARKING, name=target)
    assert row.setting == "dead_letter_exchange"
    assert row.before.value == "previous"
    assert row.after == setting


@pytest.mark.parametrize("queue_type", ["classic", "quorum", "stream"])
def test_byte_contract_uses_matching_observation_only_when_the_argument_map_is_omitted(queue_type: str) -> None:
    declared = _queue("worker", "v")
    omitted = dict(declared)
    del omitted["arguments"]
    observed = _observed_queue(
        "worker",
        "v",
        type=queue_type,
        policy=None,
        operator_policy=None,
        arguments={"x-queue-type": queue_type, "x-max-length-bytes": 1_024},
    )
    assert observed.arguments.model_dump(by_alias=True, exclude_unset=True)["x-max-length-bytes"] == 1_024
    contract = PolicyContract("byte limit", _WORKER, (PolicyCondition.byte_limit_at_most(1_024),))
    for row, verdict in ((omitted, RoutingVerdict.SATISFIED), (declared, RoutingVerdict.VIOLATED)):
        definitions = _response(
            rabbitmq_version="4.3.8",
            vhosts=[_vhost("v", queue_type)],
            queues=[row],
            global_parameters=[{"name": "internal_cluster_id", "value": _CLUSTER}],
        )
        (result,) = ClusterAuditor(definitions, queues=[observed], exchanges=[]).evaluate_policy_contracts([contract])
        assert result.verdict == verdict
        setting = result.conditions[0].evidence
        assert isinstance(setting, ConfigurationValue)
        if row is omitted:
            assert setting.value == 1_024
            assert setting.evidence[0].source == ConfigurationSource.OBSERVED_QUEUE_ARGUMENT
        else:
            assert setting.status == ConfigurationStatus.UNSET


@pytest.mark.parametrize("queue_type", ["classic", "stream"])
def test_byte_contract_leaves_negative_hand_built_limits_undetermined(queue_type: str) -> None:
    invalid = ConfigurationValue(-1, ConfigurationStatus.KNOWN, uncertainties=())
    queue = QueueNode(
        _WORKER,
        queue_type,
        True,
        queue_limits=QueueLimitsConfiguration(
            max_length_bytes=invalid,
            stream_max_length_bytes=invalid,
        ),
    )
    auditor = ClusterAuditor.from_topology(
        ClusterTopology(
            frozenset(),
            frozenset({queue}),
            frozenset(),
            frozenset(),
            cluster_id=_CLUSTER,
        )
    )
    contract = PolicyContract("zero byte budget", _WORKER, (PolicyCondition.byte_limit_at_most(0),))
    (result,) = auditor.evaluate_policy_contracts([contract])
    setting = result.conditions[0].evidence
    assert isinstance(setting, ConfigurationValue)
    assert result.verdict == RoutingVerdict.UNDETERMINED
    assert setting.uncertainties == (ConfigurationUncertainty.INVALID_VALUE,)


@pytest.mark.parametrize("queue_limits", [None, QueueLimitsConfiguration()], ids=["no-limits", "limits"])
@pytest.mark.parametrize(
    ("retained", "verdict"),
    [
        pytest.param(None, RoutingVerdict.UNDETERMINED, id="no-dlx-evidence"),
        pytest.param(
            ConfigurationValue[str](status=ConfigurationStatus.UNSET, uncertainties=()),
            RoutingVerdict.VIOLATED,
            id="explicit-unset-dlx",
        ),
    ],
)
def test_dlx_contract_on_topology_uses_dlx_evidence_independently_of_queue_limits(
    queue_limits: QueueLimitsConfiguration | None, retained: ConfigurationValue[str] | None, verdict: RoutingVerdict
) -> None:
    queue = QueueNode(_WORKER, "classic", True, queue_limits=queue_limits, classic_dead_letter_exchange=retained)
    topology = ClusterTopology(frozenset(), frozenset({queue}), frozenset(), frozenset(), cluster_id=_CLUSTER)
    auditor = ClusterAuditor.from_topology(topology)
    contract = PolicyContract("requires parking", _WORKER, (PolicyCondition.dead_letter_exchange_is(_PARKING),))

    (result,) = auditor.evaluate_policy_contracts([contract])

    assert result.verdict is verdict
    assert result.conditions[0].evidence == (retained if retained is not None else ConfigurationValue[str]())


def test_dlx_contract_detects_unset_graph_configuration_with_named_edge() -> None:
    queue = QueueNode(
        _WORKER,
        "quorum",
        True,
        quorum_delivery=QuorumDeliveryConfiguration(
            dead_letter_exchange=ConfigurationValue(status=ConfigurationStatus.UNSET, uncertainties=()),
        ),
    )
    auditor = ClusterAuditor.from_topology(
        ClusterTopology(
            frozenset(),
            frozenset({queue}),
            frozenset(),
            frozenset({TopologyEdge(_WORKER, _PARKING, EdgeKind.DEAD_LETTER)}),
            cluster_id=_CLUSTER,
        )
    )
    contract = PolicyContract("requires parking", _WORKER, (PolicyCondition.dead_letter_exchange_is(_PARKING),))
    (result,) = auditor.evaluate_policy_contracts([contract])
    assert result.verdict == RoutingVerdict.UNDETERMINED
    setting = result.conditions[0].evidence
    assert isinstance(setting, ConfigurationValue)
    assert setting.uncertainties == (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)


@pytest.mark.parametrize(
    ("routes", "verdict"),
    [
        pytest.param((("parking", "a"), ("parking", "b")), RoutingVerdict.SATISFIED, id="shared-target"),
        pytest.param((("parking", "a"), ("other", "a")), RoutingVerdict.UNDETERMINED, id="distinct-targets"),
        pytest.param((("parking", "a"),), RoutingVerdict.SATISFIED, id="single-matching-edge"),
        pytest.param((("other", "a"),), RoutingVerdict.VIOLATED, id="single-different-edge"),
    ],
)
def test_dlx_contract_on_topology_resolves_distinct_targets_independently_of_routing_keys(
    routes: tuple[tuple[str, str], ...], verdict: RoutingVerdict
) -> None:
    edges = frozenset(
        TopologyEdge(_WORKER, replace(_PARKING, name=name), EdgeKind.DEAD_LETTER, routing_key=key)
        for name, key in routes
    )
    topology = ClusterTopology(
        exchanges=frozenset(ExchangeNode(edge.target, "direct", internal=False, durable=True) for edge in edges),
        queues=frozenset({QueueNode(_WORKER, "classic", True)}),
        shovels=frozenset(),
        edges=edges,
        cluster_id=_CLUSTER,
    )
    auditor = ClusterAuditor.from_topology(topology)
    contract = PolicyContract("requires parking", _WORKER, (PolicyCondition.dead_letter_exchange_is(_PARKING),))

    (result,) = auditor.evaluate_policy_contracts([contract])
    assert result.verdict is verdict
    setting = result.conditions[0].evidence
    assert isinstance(setting, ConfigurationValue)
    if verdict is RoutingVerdict.UNDETERMINED:
        assert setting.status is ConfigurationStatus.UNKNOWN
        assert setting.uncertainties == (ConfigurationUncertainty.CONFLICTING_EVIDENCE,)
    else:
        assert setting.status is ConfigurationStatus.KNOWN
        assert setting.value == routes[0][0]

    (coverage,) = auditor.dead_letter_coverage()
    if len(routes) == 1:
        ((name, key),) = routes
        assert coverage.status is DeadLetterCoverageStatus.NO_DESTINATION
        assert coverage.dead_letter_exchange == replace(_PARKING, name=name)
        assert coverage.routing_key == key
        assert coverage.issues == ()
    else:
        assert coverage.status is DeadLetterCoverageStatus.UNDETERMINED
        assert coverage.routing_key is None
        (issue,) = coverage.issues
        assert issue.reason is DeadLetterUncertainty.CONFLICTING_ROUTES


@pytest.mark.parametrize(
    ("name", "declared", "verdict"),
    [
        ("orders://parking", True, RoutingVerdict.SATISFIED),
        ("orders://parking", False, RoutingVerdict.UNDETERMINED),
        ("[redacted 1]", True, RoutingVerdict.UNDETERMINED),
    ],
)
def test_exact_dlx_contract_with_credential_like_or_redacted_names(
    name: str, declared: bool, verdict: RoutingVerdict
) -> None:
    auditor = ClusterAuditor(
        _response(
            global_parameters=[{"name": "internal_cluster_id", "value": _CLUSTER}],
            vhosts=[_vhost("v")],
            queues=[_queue("worker", "v", **{"x-dead-letter-exchange": name})],
            exchanges=[_exchange(name, "v")] if declared else [],
        )
    )
    contract = PolicyContract(
        "exact target",
        _WORKER,
        (
            PolicyCondition.dead_letter_exchange_is(
                replace(_PARKING, name=name),
            ),
        ),
    )
    (result,) = auditor.evaluate_policy_contracts([contract])
    assert result.verdict == verdict
    setting = result.conditions[0].evidence
    assert isinstance(setting, ConfigurationValue)
    assert setting.value == (name if verdict == RoutingVerdict.SATISFIED else None)


def test_policy_contract_audit_validates_batch() -> None:
    auditor = ClusterAuditor(_response())
    with pytest.raises(TopologyAnalysisError, match="sequence of PolicyContract"):
        auditor.evaluate_policy_contracts("invalid")  # type: ignore[arg-type]
