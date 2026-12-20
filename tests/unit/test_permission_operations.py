"""Offline permission explanations with independent evidence for each check."""

from __future__ import annotations

import json
import pickle
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any, Literal

import pytest

from rabbitmq_management_sdk import ClusterAuditor, TopologyValidationError, compare_captures
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
from rabbitmq_management_sdk.topology import (
    NodeId,
    NodeKind,
    PermissionCheckStatus,
    PermissionOperationApplicability,
    PermissionOperationBatch,
    PermissionOperationGap,
    PermissionOperationQuestion,
    PermissionOperationStatus,
)

if TYPE_CHECKING:
    from rabbitmq_management_sdk.topology import PermissionOperationComparison, PermissionOperationResult

pytestmark = pytest.mark.unit
_PUBLISH = PermissionOperationQuestion(
    "payments-api", "/payments", "basic.publish", "events", routing_key="payments.refunded"
)
_CONSUME = PermissionOperationQuestion("payments-api", "/payments", "basic.consume", queue="events")
_BIND = PermissionOperationQuestion("payments-api", "/payments", "queue.bind", "events", "events", "payments.refunded")
_BATCH = PermissionOperationBatch("amqp091", "rabbit_auth_backend_internal", (_PUBLISH, _CONSUME, _BIND))


def _definitions() -> dict[str, Any]:
    return {
        "rabbitmq_version": "4.3.8",
        "vhosts": [{"name": "/payments"}],
        "exchanges": [
            {
                "vhost": "/payments",
                "name": "events",
                "type": "topic",
                "internal": False,
                "durable": True,
                "auto_delete": False,
            }
        ],
        "queues": [
            {
                "vhost": "/payments",
                "name": "events",
                "durable": True,
                "auto_delete": False,
                "arguments": {"x-queue-type": "classic"},
            }
        ],
        "permissions": [
            {"vhost": "/payments", "user": "payments-api", "configure": "", "write": "^events$", "read": "^events$"}
        ],
        "topic_permissions": [
            {
                "vhost": "/payments",
                "user": "payments-api",
                "exchange": "events",
                "write": r"^payments\.created$",
                "read": r"^payments\.created$",
            }
        ],
    }


def _auditor(definitions: dict[str, Any]) -> ClusterAuditor:
    return ClusterAuditor(ClusterDefinitionsResponse.model_validate(definitions))


def test_compare_topic_match_absence_and_omission_with_mapped_scope() -> None:
    data = _definitions()
    data["rabbitmq_version"] = "4.2.0"
    before = _auditor(data)
    data["rabbitmq_version"] = "4.3.0"
    data["topic_permissions"] = []
    after = _auditor(data)
    del data["topic_permissions"]
    omitted = _auditor(data)
    assert before.compare(after, cluster_id="mapped").permission_operations == ()
    result = before.compare(after, cluster_id="mapped", permission_operations=_BATCH)
    assert result == compare_captures(before, after, cluster_id="mapped", permission_operations=_BATCH)
    publication, consumer, binding = result.permission_operations
    assert publication.before.question == _PUBLISH
    assert publication.before.status == PermissionOperationStatus.FAIL
    assert publication.after.status == PermissionOperationStatus.PASS
    assert publication.changed is True
    assert consumer.changed is False
    assert binding.changed is True
    ordinary, topic = publication.before.checks
    assert ordinary.source.cluster_id == topic.resource.cluster_id == "mapped"
    assert ordinary.source.exchange is None
    assert (ordinary.field, ordinary.pattern, ordinary.subject, ordinary.status) == (
        "write",
        "^events$",
        "events",
        PermissionCheckStatus.MATCH,
    )
    assert (topic.source.exchange, topic.pattern, topic.subject, topic.status) == (
        "events",
        r"^payments\.created$",
        "payments.refunded",
        PermissionCheckStatus.NO_MATCH,
    )
    assert publication.after.checks[1].status == PermissionCheckStatus.NO_ADDITIONAL_TOPIC_GRANT
    assert publication.after.checks[1].candidates == ()
    missing, consume, missing_bind = before.compare(
        omitted, cluster_id="mapped", permission_operations=_BATCH
    ).permission_operations
    assert missing.before.gaps == ()
    assert missing.after.gaps == (PermissionOperationGap.TOPIC_PERMISSIONS_NOT_CAPTURED,)
    assert missing.after.checks[1].candidates is None
    assert missing.after.status == missing_bind.after.status == PermissionOperationStatus.UNDETERMINED
    assert missing.changed is missing_bind.changed is None
    assert consume.after.status == PermissionOperationStatus.PASS
    outside, *_ = before.compare(
        after, before_vhosts=[], after_vhosts=["/payments"], cluster_id="mapped", permission_operations=_BATCH
    ).permission_operations
    assert outside.before.gaps == (PermissionOperationGap.OUTSIDE_VHOST_SCOPE,)
    assert outside.before.checks == ()
    assert outside.after.status == PermissionOperationStatus.PASS
    assert outside.changed is None


def test_independent_required_checks_preserve_gaps() -> None:
    data = _definitions()
    data["permissions"][0]["write"] = "^other$"
    del data["topic_permissions"]
    publish, _, bind = _auditor(data).explain_permission_operations(_BATCH)
    assert publish.status == bind.status == PermissionOperationStatus.FAIL
    assert [check.status for check in publish.checks] == [
        PermissionCheckStatus.NO_MATCH,
        PermissionCheckStatus.UNDETERMINED,
    ]
    assert [(item.resource.kind, item.field, item.status) for item in bind.checks] == [
        (NodeKind.QUEUE, "write", PermissionCheckStatus.NO_MATCH),
        (NodeKind.EXCHANGE, "read", PermissionCheckStatus.MATCH),
        (NodeKind.EXCHANGE, "read", PermissionCheckStatus.UNDETERMINED),
    ]
    data["permissions"][0].update({"write": "^events$", "read": "^other$"})
    _, consume, bind = _auditor(data).explain_permission_operations(_BATCH)
    assert consume.status == bind.status == PermissionOperationStatus.FAIL
    assert [item.status for item in bind.checks][:2] == [PermissionCheckStatus.MATCH, PermissionCheckStatus.NO_MATCH]

    del data["permissions"]
    data["topic_permissions"] = _definitions()["topic_permissions"]
    publish, consume, bind = _auditor(data).explain_permission_operations(_BATCH)
    assert publish.status == bind.status == PermissionOperationStatus.FAIL
    assert publish.checks[0].gaps == (PermissionOperationGap.PERMISSIONS_NOT_CAPTURED,)
    assert consume.status == PermissionOperationStatus.UNDETERMINED

    data["permissions"] = []
    publish, consume, _ = _auditor(data).explain_permission_operations(_BATCH)
    assert publish.checks[0].status == consume.checks[0].status == PermissionCheckStatus.NO_ORDINARY_GRANT


@pytest.mark.parametrize(
    ("pattern", "key", "expected", "gap"),
    [
        ("", "", PermissionCheckStatus.MATCH, None),
        ("^$", "", PermissionCheckStatus.MATCH, None),
        ("", "x", PermissionCheckStatus.NO_MATCH, None),
        (".*", "", PermissionCheckStatus.MATCH, None),
        (r"^p\.r$", "p.r", PermissionCheckStatus.MATCH, None),
        (r"^p\.r$", "p-r", PermissionCheckStatus.NO_MATCH, None),
        ("^p.r$", "p.r", PermissionCheckStatus.UNDETERMINED, PermissionOperationGap.UNSUPPORTED_PATTERN),
        (
            "^{username}$",
            "payments-api",
            PermissionCheckStatus.UNDETERMINED,
            PermissionOperationGap.UNSUPPORTED_PATTERN,
        ),
        ("^(a+)+$", "a" * 50, PermissionCheckStatus.UNDETERMINED, PermissionOperationGap.UNSUPPORTED_PATTERN),
        ("^" + "a" * 511 + "$", "a", PermissionCheckStatus.UNDETERMINED, PermissionOperationGap.UNSUPPORTED_PATTERN),
        ("^$", None, PermissionCheckStatus.UNDETERMINED, PermissionOperationGap.KEY_NOT_SUPPLIED),
        (".*", "x\n", PermissionCheckStatus.UNDETERMINED, PermissionOperationGap.UNSUPPORTED_KEY),
        (".*", "é", PermissionCheckStatus.UNDETERMINED, PermissionOperationGap.UNSUPPORTED_KEY),
    ],
)
def test_bounded_pattern_forms_and_key_evidence(
    pattern: str, key: str | None, expected: PermissionCheckStatus, gap: PermissionOperationGap | None
) -> None:
    data = _definitions()
    data["topic_permissions"][0]["write"] = pattern
    batch = replace(_BATCH, questions=(replace(_PUBLISH, routing_key=key),))
    (result,) = _auditor(data).explain_permission_operations(batch)
    topic = result.checks[1]
    assert (topic.status, topic.pattern, topic.subject) == (expected, pattern, key)
    assert topic.gaps == ((gap,) if gap is not None else ())


def test_default_internal_and_missing_resources_are_independent_of_patterns() -> None:
    data = _definitions()
    data["permissions"][0]["write"] = r"^amq\.default$"
    default = replace(_PUBLISH, exchange="")
    explicit = replace(_PUBLISH, exchange="amq.default")
    batch = replace(_BATCH, questions=(default, explicit))
    implicit, named = _auditor(data).explain_permission_operations(batch)
    assert implicit.status == PermissionOperationStatus.PASS
    assert implicit.resources[0].identity.name == ""
    assert implicit.checks[0].subject == "amq.default"
    assert named.status == PermissionOperationStatus.UNDETERMINED
    assert not named.resources[0].captured
    assert named.checks[0].status == PermissionCheckStatus.MATCH

    data["permissions"][0]["write"] = ".*"
    data["exchanges"][0]["internal"] = True
    data["topic_permissions"] = []
    batch = replace(_BATCH, questions=(_PUBLISH, _BIND, replace(_BIND, exchange="")))
    internal, bind, default_bind = _auditor(data).explain_permission_operations(batch)
    assert internal.applicability == default_bind.applicability == PermissionOperationApplicability.INAPPLICABLE
    assert internal.status == default_bind.status == PermissionOperationStatus.UNDETERMINED
    assert len(internal.checks) == len(default_bind.checks) == 1
    assert internal.checks[0].status == default_bind.checks[0].status == PermissionCheckStatus.MATCH
    assert bind.status == PermissionOperationStatus.PASS
    del data["exchanges"][0]["internal"]
    publish, *_ = _auditor(data).explain_permission_operations(_BATCH)
    assert publish.checks[0].status == PermissionCheckStatus.MATCH
    assert publish.status == PermissionOperationStatus.UNDETERMINED
    assert PermissionOperationGap.EXCHANGE_INTERNAL_NOT_CAPTURED in publish.gaps


def test_conflicts_scope_assumptions_and_independent_management_tags() -> None:
    data = _definitions()
    data["permissions"].extend(
        [
            data["permissions"][0].copy(),
            {**data["permissions"][0], "configure": ".*"},
            {**data["permissions"][0], "vhost": "/other"},
            {**data["permissions"][0], "user": "other"},
        ]
    )
    data["topic_permissions"].append({**data["topic_permissions"][0], "exchange": "other"})
    result, *_ = _auditor(data).explain_permission_operations(_BATCH)
    assert result.status == PermissionOperationStatus.FAIL
    assert result.checks[0].gaps == (PermissionOperationGap.CONFLICTING_GRANTS,)
    assert result.checks[0].candidates is not None
    assert len(result.checks[0].candidates) == 2
    assert result.checks[1].status == PermissionCheckStatus.NO_MATCH
    data["users"] = [
        {
            "name": "payments-api",
            "tags": ["administrator"],
            "password_hash": "synthetic-hidden",
            "hashing_algorithm": "sha256",
        }
    ]
    assert _auditor(data).explain_permission_operations(_BATCH)[0] == result
    assert "synthetic-hidden" not in repr(result)

    for batch, gap in (
        (replace(_BATCH, protocol="amqp10"), PermissionOperationGap.UNSUPPORTED_PROTOCOL),
        (replace(_BATCH, authorization_backend="ldap"), PermissionOperationGap.UNSUPPORTED_BACKEND),
    ):
        result, *_ = _auditor(data).explain_permission_operations(batch)
        assert result.status == PermissionOperationStatus.UNDETERMINED
        assert gap in result.checks[0].gaps and gap in result.checks[1].gaps

    for versions, gap in (
        ({"rabbitmq_version": "4.3.10"}, PermissionOperationGap.UNSUPPORTED_BROKER_VERSION),
        ({"rabbitmq_version": "4.3.8", "rabbit_version": "4.2.9"}, PermissionOperationGap.CONFLICTING_BROKER_VERSIONS),
        ({}, PermissionOperationGap.BROKER_VERSION_NOT_CAPTURED),
    ):
        data.pop("rabbitmq_version", None)
        data.pop("rabbit_version", None)
        data.update(versions)
        auditor = ClusterAuditor.from_topology(_auditor(data).topology)
        result, *_ = auditor.explain_permission_operations(_BATCH)
        assert result.status == PermissionOperationStatus.UNDETERMINED
        assert gap in result.checks[0].gaps and gap in result.checks[1].gaps
    with pytest.raises(TopologyValidationError, match="at most 100"):
        replace(_BATCH, questions=(_PUBLISH,) * 101)


@pytest.mark.parametrize(
    "version", ["4.2.0", "4.2.8", "4.2.9", "4.3.0", "4.3.6", "4.3.8", "4.3.9", "4.4.0", "4.4.1", "4.4.2"]
)
def test_permission_checks_support_verified_patch_ranges(version: str) -> None:
    auditor = _auditor({**_definitions(), "rabbitmq_version": version})
    publish, consume, bind = auditor.explain_permission_operations(_BATCH)
    assert publish.status == bind.status == PermissionOperationStatus.FAIL
    assert consume.status == PermissionOperationStatus.PASS
    assert publish.broker_versions == (version,)


@pytest.mark.parametrize(
    "version",
    [
        "4.1.9",
        "4.2.10",
        "4.3.10",
        "4.4.3",
        "4.5.0",
        "4.3.0-rc.1",
        "4.3.9+custom",
        "4.3.09",
        "4.4.2-rc.1",
        "4.4.2+custom",
        "4.4.02",
        "4.4",
    ],
)
def test_outside_verified_stable_release_ranges_remains_undetermined(version: str) -> None:
    auditor = _auditor({**_definitions(), "rabbitmq_version": version})
    for result in auditor.explain_permission_operations(_BATCH):
        assert result.status == PermissionOperationStatus.UNDETERMINED
        assert PermissionOperationGap.UNSUPPORTED_BROKER_VERSION in result.gaps


@pytest.mark.parametrize("version", ["4.3.9", "4.4.0", "4.4.1", "4.4.2"])
def test_topic_binding_substitutions_remain_undetermined(version: str) -> None:
    data = _definitions()
    data["rabbitmq_version"] = version
    data["topic_permissions"][0]["read"] = "^{username}$"
    batch = replace(_BATCH, questions=(replace(_BIND, routing_key="payments-api"),))
    (binding,) = _auditor(data).explain_permission_operations(batch)
    assert binding.status == PermissionOperationStatus.UNDETERMINED
    assert binding.checks[-1].gaps == (PermissionOperationGap.UNSUPPORTED_PATTERN,)


def test_topic_candidates_are_canonical_and_opaque_patterns_are_unavailable() -> None:
    data = _definitions()
    first = data["topic_permissions"][0]
    second = {**first, "write": r"^payments\.refunded$"}
    data["topic_permissions"] = [second, first, first.copy()]
    result = _auditor(data).explain_permission_operations(_BATCH)[0]
    assert result.status == PermissionOperationStatus.UNDETERMINED
    topic = result.checks[1]
    assert topic.gaps == (PermissionOperationGap.CONFLICTING_GRANTS,)
    assert topic.candidates is not None
    assert tuple(row.write_pattern for row in topic.candidates) == (first["write"], second["write"])
    data["topic_permissions"].reverse()
    assert _auditor(data).explain_permission_operations(_BATCH)[0] == result

    data["topic_permissions"] = [{**first, "write": "^token=fake-value$"}]
    result = _auditor(data).explain_permission_operations(_BATCH)[0]
    assert result.status == PermissionOperationStatus.UNDETERMINED
    assert result.checks[1].gaps == (PermissionOperationGap.OPAQUE_PATTERN,)
    assert "fake-value" not in repr(result)


def test_conflicting_exchange_evidence_preserves_the_ordinary_check() -> None:
    data = _definitions()
    exchange = ExchangeResponse.model_validate({**data["exchanges"][0], "type": "direct"})
    auditor = ClusterAuditor(ClusterDefinitionsResponse.model_validate(data), queues=[], exchanges=[exchange])
    publish, _, bind = auditor.explain_permission_operations(_BATCH)
    assert publish.status == bind.status == PermissionOperationStatus.UNDETERMINED
    assert publish.resources[0].captured
    assert publish.checks[0].status == PermissionCheckStatus.MATCH
    assert publish.checks[1].gaps == (PermissionOperationGap.CONFLICTING_EXCHANGE_TYPES,)


def test_anchored_credentials_are_redacted_only_in_operation_explanations() -> None:
    data = _definitions()
    configure_marker = "^Basic synthetic-configure-marker$"
    write_marker = r"^Bearer synthetic-write\.marker$"
    topic_marker = "^Basic synthetic-topic-marker$"
    data["permissions"][0]["configure"] = configure_marker
    data["permissions"][0]["write"] = write_marker
    data["topic_permissions"][0]["write"] = topic_marker
    before = _auditor(data)
    data["permissions"][0]["write"] = "^events$"
    after = _auditor(data)

    consume, publish = before.explain_permission_operations(replace(_BATCH, questions=(_CONSUME, _PUBLISH)))
    assert consume.status == PermissionOperationStatus.PASS
    assert consume.checks[0].pattern == "^events$"
    assert consume.checks[0].gaps == ()
    assert publish.status == PermissionOperationStatus.UNDETERMINED
    assert all(check.gaps == (PermissionOperationGap.OPAQUE_PATTERN,) for check in publish.checks)
    assert all(check.pattern == "[redacted]" for check in publish.checks)
    (configure_only,) = after.explain_permission_operations(replace(_BATCH, questions=(_CONSUME,)))
    assert configure_only.status == PermissionOperationStatus.PASS
    assert configure_only.checks[0].gaps == ()

    comparison = before.compare(after, cluster_id="mapped", permission_operations=_BATCH)
    assert (
        comparison.permission_operations
        == compare_captures(before, after, cluster_id="mapped", permission_operations=_BATCH).permission_operations
    )
    results: tuple[PermissionOperationResult | PermissionOperationComparison, ...] = (
        consume,
        publish,
        configure_only,
        *comparison.permission_operations,
    )
    for result in results:
        for marker in ("synthetic-configure-marker", "synthetic-write", "synthetic-topic-marker"):
            assert marker not in repr(result)
            assert marker not in json.dumps(asdict(result))
            assert marker.encode() not in pickle.dumps(result)

    principal = before.principal_permissions_inventory().by_principal["payments-api"]
    assert principal.permissions is not None and principal.topic_permissions is not None
    assert principal.permissions[0][1].configure_pattern == configure_marker
    assert principal.topic_permissions[0][1].write_pattern == topic_marker
    (raw_change,) = comparison.permissions.changed
    assert raw_change.before is not None
    assert raw_change.before[0].write_pattern == write_marker


def test_bind_keeps_exchange_checks_when_only_the_queue_name_is_unsupported() -> None:
    data = _definitions()
    data["queues"][0]["name"] = "café"
    data["permissions"][0].update(write=".*", read="^other$")
    data["topic_permissions"] = []
    literal = replace(_BIND, queue="café")
    batch = replace(
        _BATCH, questions=(literal, replace(literal, queue=""), replace(literal, queue="amq.rabbitmq.reply-to"))
    )
    before = _auditor(data)
    refused, *unsupported = before.explain_permission_operations(batch)
    assert refused.status == PermissionOperationStatus.FAIL
    assert [check.status for check in refused.checks] == [
        PermissionCheckStatus.UNDETERMINED,
        PermissionCheckStatus.NO_MATCH,
        PermissionCheckStatus.NO_ADDITIONAL_TOPIC_GRANT,
    ]
    assert refused.checks[0].gaps == (PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME,)
    assert refused.checks[1].gaps == refused.checks[2].gaps == ()
    for result in unsupported:
        assert result.gaps == (PermissionOperationGap.UNSUPPORTED_QUEUE_CONTEXT,)
        assert result.checks == ()
        assert result.status == PermissionOperationStatus.UNDETERMINED
    unsafe_batch = replace(batch, questions=(replace(literal, queue="amq.rabbitmq.reply-to\n.generated"),))
    (unsafe,) = before.explain_permission_operations(unsafe_batch)
    assert unsafe.status == PermissionOperationStatus.UNDETERMINED
    assert all(check.resource.kind == NodeKind.QUEUE for check in unsafe.checks)
    data["permissions"][0]["read"] = "^events$"
    after = _auditor(data)
    uncertain = after.explain_permission_operations(batch)[0]
    assert uncertain.checks[1].status == PermissionCheckStatus.MATCH
    assert uncertain.gaps == (PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME,)
    assert uncertain.status == PermissionOperationStatus.UNDETERMINED
    change = before.compare(after, cluster_id="mapped", permission_operations=batch).permission_operations[0]
    assert change.changed is None


def test_unrelated_binding_does_not_supply_permission_exchange_evidence() -> None:
    data = _definitions()
    data["exchanges"] = []
    data["permissions"][0]["write"] = ".*"
    data["topic_permissions"] = []
    batch = replace(_BATCH, questions=(replace(_PUBLISH, exchange="amq.topic"),))
    before = _auditor(data)
    data["bindings"] = [
        {
            "vhost": "/payments",
            "source": "amq.topic",
            "destination": "events",
            "destination_type": "queue",
            "routing_key": "payments.unrelated",
            "arguments": {},
        }
    ]
    after = _auditor(data)
    identity = NodeId("/payments", "amq.topic", NodeKind.EXCHANGE)
    assert identity not in before.topology.nodes_by_id and identity in after.topology.nodes_by_id
    (prior,) = before.explain_permission_operations(batch)
    (later,) = after.explain_permission_operations(batch)
    assert prior == later
    assert later.status == PermissionOperationStatus.UNDETERMINED
    assert not later.resources[0].captured
    (change,) = compare_captures(before, after, cluster_id="mapped", permission_operations=batch).permission_operations
    assert change.before == change.after and change.changed is None

    observation = ExchangeResponse.model_validate(
        {
            **_definitions()["exchanges"][0],
            "name": "amq.topic",
        }
    )
    observed_before = ClusterAuditor(before.definitions, queues=[], exchanges=[observation])
    observed_after = ClusterAuditor(after.definitions, queues=[], exchanges=[observation])
    (supported,) = ClusterAuditor.from_topology(
        pickle.loads(pickle.dumps(observed_after.topology))
    ).explain_permission_operations(batch)
    assert observed_before.explain_permission_operations(batch) == (supported,)
    assert supported.status == PermissionOperationStatus.PASS
    assert supported.resources[0].captured


def _utf8_topic_definitions(name: str = "café") -> dict[str, Any]:
    data = _definitions()
    data["global_parameters"] = [{"name": "internal_cluster_id", "value": "topic-broker"}]
    data["exchanges"][0]["name"] = name
    data["queues"][0]["name"] = "sink"
    data["permissions"][0].update(write=".*", read=".*")
    data["topic_permissions"][0].update(exchange=name, write="^ok$", read="^ok$")
    return data


def _observe_exchange(data: dict[str, Any]) -> ClusterAuditor:
    return ClusterAuditor(
        ClusterDefinitionsResponse.model_validate(data),
        queues=[],
        exchanges=[ExchangeResponse.model_validate(data["exchanges"][0])],
    )


@pytest.mark.parametrize("topic_rows", ["matching", "absent", "omitted", "conflicting"])
def test_utf8_exchange_topic_checks_use_the_key_independently(
    topic_rows: Literal["matching", "absent", "omitted", "conflicting"],
) -> None:
    data = _utf8_topic_definitions()
    topic = data["topic_permissions"][0]
    if topic_rows == "absent":
        data["topic_permissions"] = [{**topic, "exchange": "cafe"}]
    elif topic_rows == "omitted":
        del data["topic_permissions"]
    elif topic_rows == "conflicting":
        data["topic_permissions"].append({**topic, "write": "^other$", "read": "^other$"})

    publish = replace(_PUBLISH, exchange="café")
    bind = replace(_BIND, exchange="café", queue="sink")
    batch = replace(
        _BATCH,
        questions=tuple(replace(question, routing_key=key) for question in (publish, bind) for key in ("other", "ok")),
    )
    auditor = _observe_exchange(data)
    results = auditor.explain_permission_operations(batch)
    other_status, ok_status = {
        "matching": (PermissionCheckStatus.NO_MATCH, PermissionCheckStatus.MATCH),
        "absent": (PermissionCheckStatus.NO_ADDITIONAL_TOPIC_GRANT, PermissionCheckStatus.NO_ADDITIONAL_TOPIC_GRANT),
        "omitted": (PermissionCheckStatus.UNDETERMINED, PermissionCheckStatus.UNDETERMINED),
        "conflicting": (PermissionCheckStatus.UNDETERMINED, PermissionCheckStatus.UNDETERMINED),
    }[topic_rows]
    expected_gaps = {
        "omitted": (PermissionOperationGap.TOPIC_PERMISSIONS_NOT_CAPTURED,),
        "conflicting": (PermissionOperationGap.CONFLICTING_GRANTS,),
    }.get(topic_rows, ())
    for row in results:
        ordinary, topic_check = row.checks[-2:]
        assert ordinary.subject == "café"
        assert ordinary.status == PermissionCheckStatus.UNDETERMINED
        assert ordinary.gaps == (PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME,)
        assert topic_check.source.exchange == "café"
        assert topic_check.subject == row.question.routing_key
        assert topic_check.gaps == expected_gaps
        assert row.applicability == PermissionOperationApplicability.APPLICABLE
        if row.question.operation == "queue.bind":
            assert row.checks[0].status == PermissionCheckStatus.MATCH
        assert topic_check.status == (other_status if row.question.routing_key == "other" else ok_status)
        if topic_rows == "omitted":
            assert topic_check.candidates is None
        else:
            assert topic_check.candidates is not None
            assert len(topic_check.candidates) == {"absent": 0, "matching": 1, "conflicting": 2}[topic_rows]
        assert row.status == (
            PermissionOperationStatus.FAIL
            if topic_check.status == PermissionCheckStatus.NO_MATCH
            else PermissionOperationStatus.UNDETERMINED
        )

    transferred = ClusterAuditor.from_topology(pickle.loads(pickle.dumps(auditor.topology)))
    assert transferred.explain_permission_operations(batch) == results
    reference = _observe_exchange(_utf8_topic_definitions())
    comparison = reference.compare(transferred, permission_operations=batch).permission_operations
    assert comparison == compare_captures(reference, transferred, permission_operations=batch).permission_operations
    assert tuple(row.before for row in comparison) == reference.explain_permission_operations(batch)
    assert tuple(row.after for row in comparison) == results
    assert all(
        row.changed is (False if row.after.status == PermissionOperationStatus.FAIL else None) for row in comparison
    )


@pytest.mark.parametrize("exchange_type", ["direct", "fanout", "headers"])
@pytest.mark.parametrize("topic_rows", ["present", "omitted", "empty"])
def test_known_non_topic_exchange_needs_internal_flag_only_for_publish(exchange_type: str, topic_rows: str) -> None:
    data = _definitions()
    data["exchanges"][0]["type"] = exchange_type
    del data["exchanges"][0]["internal"]
    if topic_rows == "omitted":
        del data["topic_permissions"]
    elif topic_rows == "empty":
        data["topic_permissions"] = []

    publish, _, bind = _auditor(data).explain_permission_operations(_BATCH)
    assert [check.status for check in publish.checks] == [PermissionCheckStatus.MATCH]
    assert publish.checks[0].gaps == ()
    assert publish.applicability == PermissionOperationApplicability.UNDETERMINED
    assert publish.status == PermissionOperationStatus.UNDETERMINED
    assert publish.gaps == (PermissionOperationGap.EXCHANGE_INTERNAL_NOT_CAPTURED,)
    assert [check.status for check in bind.checks] == [PermissionCheckStatus.MATCH, PermissionCheckStatus.MATCH]
    assert bind.applicability == PermissionOperationApplicability.APPLICABLE
    assert bind.status == PermissionOperationStatus.PASS
    assert bind.gaps == ()

    data["permissions"][0]["write"] = "^other$"
    denied = _auditor(data).explain_permission_operations(_BATCH)[0]
    assert len(denied.checks) == 1
    assert denied.checks[0].status == PermissionCheckStatus.NO_MATCH
    assert denied.gaps == (PermissionOperationGap.EXCHANGE_INTERNAL_NOT_CAPTURED,)
    assert denied.status == PermissionOperationStatus.FAIL


@pytest.mark.parametrize(
    ("restriction", "gap"),
    [
        ("unresolved", PermissionOperationGap.RESOURCE_NOT_CAPTURED),
        ("unsafe_name", PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME),
        ("long_name", PermissionOperationGap.UNSUPPORTED_RESOURCE_NAME),
        ("key", PermissionOperationGap.UNSUPPORTED_KEY),
        ("protocol", PermissionOperationGap.UNSUPPORTED_PROTOCOL),
        ("backend", PermissionOperationGap.UNSUPPORTED_BACKEND),
        ("version", PermissionOperationGap.UNSUPPORTED_BROKER_VERSION),
        ("scope", PermissionOperationGap.OUTSIDE_VHOST_SCOPE),
    ],
)
def test_utf8_exchange_topic_checks_still_require_supported_context(
    restriction: str, gap: PermissionOperationGap
) -> None:
    name = {"unsafe_name": "ca\nfé", "long_name": "é" * 128}.get(restriction, "café")
    data = _utf8_topic_definitions(name)
    if restriction == "unresolved":
        data["exchanges"] = []
    if restriction == "version":
        data["rabbitmq_version"] = "4.3.10"
    batch = PermissionOperationBatch(
        "amqp10" if restriction == "protocol" else "amqp091",
        "ldap" if restriction == "backend" else _BATCH.authorization_backend,
        tuple(
            replace(q, exchange=name, routing_key="é" if restriction == "key" else "other")
            for q in (_PUBLISH, replace(_BIND, queue="sink"))
        ),
    )
    auditor = _auditor(data) if restriction == "unresolved" else _observe_exchange(data)
    for result in auditor.explain_permission_operations(batch, vhosts=[] if restriction == "scope" else None):
        assert result.status == PermissionOperationStatus.UNDETERMINED
        assert gap in result.gaps
        if restriction == "scope":
            assert result.checks == ()
        else:
            assert result.checks[-1].status == PermissionCheckStatus.UNDETERMINED
            assert gap in result.checks[-1].gaps


def test_topic_publish_requires_internal_evidence_and_bind_uses_topic_type() -> None:
    data = _definitions()
    del data["exchanges"][0]["internal"]
    publish, _, bind = _auditor(data).explain_permission_operations(_BATCH)
    assert publish.status == PermissionOperationStatus.UNDETERMINED
    assert publish.checks[0].status == PermissionCheckStatus.MATCH
    assert publish.checks[1].status == PermissionCheckStatus.UNDETERMINED
    assert publish.checks[1].gaps == (PermissionOperationGap.EXCHANGE_INTERNAL_NOT_CAPTURED,)
    assert bind.status == PermissionOperationStatus.FAIL
    assert bind.checks[2].status == PermissionCheckStatus.NO_MATCH

    data["exchanges"][0]["internal"] = True
    publish, _, bind = _auditor(data).explain_permission_operations(_BATCH)
    assert publish.applicability == PermissionOperationApplicability.INAPPLICABLE
    assert publish.gaps == (PermissionOperationGap.INTERNAL_EXCHANGE,)
    assert len(publish.checks) == 1
    assert publish.checks[0].status == PermissionCheckStatus.MATCH
    assert publish.status == PermissionOperationStatus.UNDETERMINED
    assert bind.checks[2].status == PermissionCheckStatus.NO_MATCH
