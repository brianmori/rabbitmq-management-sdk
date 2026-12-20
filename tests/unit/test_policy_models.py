"""Tests for policy request and response schemas."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError
from tests.shared.parser_fixtures import _policy, _queue

from rabbitmq_management_sdk import (
    ClusterAuditor,
    DelayedRetryType,
    OperatorPolicyApplyTo,
    OperatorPolicyRequest,
    PolicyApplyTo,
    PolicyDefinition,
    PolicyDefinitionResponse,
    PolicyRequest,
    PolicyResponse,
    TopologyDefinitionsError,
)
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ExportPolicySettings

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.unit
def test_policy_request_serializes_wire_aliases_and_plugin_keys() -> None:
    request = PolicyRequest(
        pattern="^orders\\.",
        definition=PolicyDefinition.model_validate(
            {
                "dead-letter-exchange": "orders.dlx",
                "federation-upstream-set": "all",
            }
        ),
        priority=10,
        apply_to=PolicyApplyTo.QUEUES,
    )

    assert request.model_dump(by_alias=True, exclude_none=True) == {
        "pattern": "^orders\\.",
        "definition": {
            "dead-letter-exchange": "orders.dlx",
            "federation-upstream-set": "all",
        },
        "priority": 10,
        "apply-to": "queues",
    }


@pytest.mark.unit
def test_policy_member_placement_tag_accepts_raw_dictionary_and_preserves_plugin_entries() -> None:
    wire = {"member-placement-tag": " AZ-é ", "plugin-setting": {"keep": [None]}}
    definition = PolicyDefinition.model_validate(wire)

    assert definition.member_placement_tag == " AZ-é "
    assert PolicyDefinition(member_placement_tag=" AZ-é ").model_dump(by_alias=True, exclude_none=True) == {
        "member-placement-tag": " AZ-é "
    }
    assert definition.model_dump(by_alias=True, exclude_none=True) == wire
    assert "member-placement-tag" not in (definition.model_extra or {})


@pytest.mark.unit
@pytest.mark.parametrize("field", ["member_placement_tag", "member-placement-tag"])
@pytest.mark.parametrize("value", ["", 0, False, 1.5, b"az", {"key": "az"}])
def test_policy_member_placement_tag_requires_nonempty_string(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        PolicyDefinition.model_validate({field: value})


@pytest.mark.unit
def test_policy_request_requires_all_rabbitmq_payload_fields() -> None:
    with pytest.raises(ValidationError):
        PolicyRequest.model_validate(
            {
                "pattern": ".*",
                "definition": {"max-length": 1000},
                "apply-to": "queues",
            }
        )


@pytest.mark.unit
@pytest.mark.parametrize("request_model", [PolicyRequest, OperatorPolicyRequest])
@pytest.mark.parametrize("priority", ["1.5", float("nan"), float("inf"), float("-inf")])
def test_policy_requests_require_a_finite_numeric_priority(
    request_model: type[PolicyRequest] | type[OperatorPolicyRequest], priority: object
) -> None:
    with pytest.raises(ValidationError, match="priority"):
        request_model.model_validate(
            {"pattern": ".*", "definition": {"max-length": 1000}, "priority": priority, "apply-to": "queues"}
        )


@pytest.mark.unit
@pytest.mark.parametrize("request_model", [PolicyRequest, OperatorPolicyRequest])
@pytest.mark.parametrize("priority", [2, 2.0, "2"])
def test_policy_requests_preserve_integer_priority_inputs(
    request_model: type[PolicyRequest] | type[OperatorPolicyRequest], priority: object
) -> None:
    request = request_model.model_validate(
        {"pattern": ".*", "definition": {"max-length": 1000}, "priority": priority, "apply-to": "queues"}
    )
    assert type(request.priority) is int
    assert request.priority == 2


@pytest.mark.unit
def test_operator_policy_rejects_exchange_scope() -> None:
    with pytest.raises(ValidationError):
        OperatorPolicyRequest.model_validate(
            {
                "pattern": ".*",
                "definition": {"max-length": 1000},
                "priority": 0,
                "apply-to": "exchanges",
            }
        )

    request = OperatorPolicyRequest(
        pattern=".*",
        definition=PolicyDefinition(max_length=1000),
        priority=0,
        apply_to=OperatorPolicyApplyTo.QUEUES,
    )
    assert request.apply_to == "queues"


@pytest.mark.unit
def test_policy_models_are_frozen() -> None:
    request = PolicyRequest(
        pattern=".*",
        definition=PolicyDefinition(max_length=1000),
        priority=0,
        apply_to=PolicyApplyTo.ALL,
    )

    with pytest.raises(ValidationError):
        request.priority = 1  # type: ignore[misc]


@pytest.mark.unit
def test_policy_api_and_definitions_export_use_independent_models() -> None:
    response = PolicyResponse.model_validate(
        {
            "vhost": "/",
            "name": "limits",
            "pattern": ".*",
            "definition": {"max-length": 1000},
            "priority": 0,
            "apply-to": "queues",
        }
    )

    assert isinstance(response.definition, PolicyDefinitionResponse)
    assert not isinstance(response.definition, PolicyDefinition)
    assert not isinstance(ExportPolicySettings.from_fields(max_length=1000), PolicyDefinition)
    assert not issubclass(PolicyResponse, PolicyRequest)


@pytest.mark.unit
@pytest.mark.parametrize("value", [True, "1", 1.0])
def test_policy_definition_integer_fields_reject_coerced_numbers_in_file_replay(tmp_path: Path, value: object) -> None:
    definition = {"message-ttl": value}
    with pytest.raises(ValidationError, match="message-ttl"):
        PolicyDefinitionResponse.model_validate(definition)

    policies = [
        _policy("a", ".*", "queues", 1, definition=definition),
        _policy("b", ".*", "queues", 1, definition={"message-ttl": 1}),
    ]
    path = tmp_path / "definitions.json"
    path.write_text(json.dumps({"policies": policies}), encoding="utf-8")
    with pytest.raises(TopologyDefinitionsError) as error:
        ClusterAuditor.from_files(path)
    cause = error.value.__cause__
    assert isinstance(cause, ValidationError)
    assert [row["loc"] for row in cause.errors()] == [("policies", 0, "definition", "message-ttl")]


@pytest.mark.unit
@pytest.mark.parametrize("locator", ["random", "least-leaders"])
def test_policy_response_preserves_legacy_queue_leader_locator(locator: str) -> None:
    wire = _policy("placement", "^orders$", "quorum_queues", 0, definition={"queue-leader-locator": locator})

    response = PolicyResponse.model_validate_json(json.dumps(wire))

    assert response.definition.queue_leader_locator == locator
    assert response.model_dump(by_alias=True) == wire
    assert PolicyResponse.model_validate_json(response.model_dump_json(by_alias=True)) == response


@pytest.mark.unit
def test_policy_response_rejects_queue_only_legacy_leader_locator() -> None:
    with pytest.raises(ValidationError):
        PolicyDefinitionResponse.model_validate({"queue-leader-locator": "min-masters"})


@pytest.mark.unit
@pytest.mark.parametrize("locator", ["random", "least-leaders"])
def test_definitions_load_with_legacy_policy_queue_leader_locator(tmp_path: Path, locator: str) -> None:
    wire = {
        "rabbitmq_version": "4.3.8",
        "queues": [_queue("orders", "t", **{"x-queue-type": "quorum"})],
        "policies": [
            _policy("placement", "^orders$", "quorum_queues", 0, definition={"queue-leader-locator": locator}),
        ],
    }
    path = tmp_path / "definitions.json"
    path.write_text(json.dumps(wire), encoding="utf-8")

    auditor = ClusterAuditor.from_files(path)

    (policy,) = auditor.definitions.policies
    assert policy.definition.queue_leader_locator == locator
    assert auditor.definitions.model_dump(by_alias=True, exclude_unset=True) == wire
    (coverage,) = auditor.audit().policy_inventory.policies
    assert coverage.declaration.id.name == "placement"


@pytest.mark.unit
@pytest.mark.parametrize("retry_type", list(DelayedRetryType))
def test_policy_quorum_configuration_names_and_aliases(retry_type: DelayedRetryType) -> None:
    definition = PolicyDefinition(
        delayed_retry_type=retry_type,
        delayed_retry_min=1000,
        delayed_retry_max=30_000,
        consumer_timeout=0,
        consumer_disconnected_timeout=60_000,
    )
    wire = definition.model_dump(by_alias=True, exclude_none=True)
    assert wire == {
        "delayed-retry-type": retry_type.value,
        "delayed-retry-min": 1000,
        "delayed-retry-max": 30_000,
        "consumer-timeout": 0,
        "consumer-disconnected-timeout": 60_000,
    }
    assert PolicyDefinition.model_validate(wire) == definition


@pytest.mark.unit
@pytest.mark.parametrize(
    "values",
    [
        {"delayed-retry-type": "all"},
        {"delayed-retry-type": "failed"},
        {"delayed-retry-type": "returned"},
        {"delayed-retry-type": "invalid"},
        {"delayed-retry-min": 1000, "delayed-retry-max": 999},
        {"delayed-retry-type": "disabled", "delayed-retry-min": 1000, "delayed-retry-max": 999},
    ],
)
def test_policy_retry_constraints_match_broker_validation(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PolicyDefinition.model_validate(values)


@pytest.mark.unit
@pytest.mark.parametrize("field", ["delayed-retry-min", "delayed-retry-max"])
@pytest.mark.parametrize("value", [0, -1, 1.5, True, "1000", "1s"])
def test_policy_retry_delays_require_positive_integer_milliseconds(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        PolicyDefinition.model_validate({field: value})


@pytest.mark.unit
@pytest.mark.parametrize("field", ["consumer-timeout", "consumer-disconnected-timeout"])
@pytest.mark.parametrize("value", [-1, 1.5, True, "1000", "1s"])
def test_policy_timeouts_require_nonnegative_integer_milliseconds(field: str, value: object) -> None:
    with pytest.raises(ValidationError):
        PolicyDefinition.model_validate({field: value})


@pytest.mark.unit
@pytest.mark.parametrize(
    "values",
    [
        {},
        {"delayed-retry-type": "disabled"},
        {"delayed-retry-min": 1},
        {"delayed-retry-max": 1},
        {"delayed-retry-type": "all", "delayed-retry-min": 1},
        {"delayed-retry-min": 1, "delayed-retry-max": 1},
        {"consumer-timeout": 0, "consumer-disconnected-timeout": 0},
    ],
)
def test_policy_accepts_independent_bounds_disabled_retry_and_zero_timeouts(values: dict[str, object]) -> None:
    assert PolicyDefinition.model_validate(values).model_dump(by_alias=True, exclude_none=True) == values
