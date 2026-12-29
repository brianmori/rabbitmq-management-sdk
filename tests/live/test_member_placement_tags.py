"""Quorum member placement tag declarations on the disposable brokers."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest
from tests.shared.live_broker import wait_for

from rabbitmq_management_sdk import (
    AuditCapture,
    BadRequestError,
    OperatorPolicyApplyTo,
    OperatorPolicyRequest,
    PolicyApplyTo,
    PolicyDefinition,
    PolicyRequest,
    QueueRequest,
    QuorumQueueRequest,
)
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QuorumQueueResponse

if TYPE_CHECKING:
    from typing import Any

    from tests.shared.live_broker import ManagementAPI

    from rabbitmq_management_sdk import RabbitMQClient

pytestmark = pytest.mark.live


@pytest.mark.parametrize("declaration", ["raw", "sdk"])
def test_member_placement_tag_survives_declaration_and_read_back(
    live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI, declaration: str
) -> None:
    if (live_client.version.major, live_client.version.minor) < (4, 4):
        pytest.skip("member placement tags require RabbitMQ 4.4 or later")

    name = "placement"
    path = f"queues/{quote(live_vhost, safe='')}/{name}"
    arguments = {"x-queue-type": "quorum", "x-member-placement-tag": "az"}
    if declaration == "raw":
        management_api.request("PUT", path, {"durable": True, "arguments": arguments})
    else:
        live_client.queues.create(name, QueueRequest.model_validate({"arguments": arguments}))

    raw = management_api.request("GET", path)
    assert isinstance(raw, dict)
    assert raw["arguments"] == arguments
    (exported,) = (
        row for row in live_client.admin.export_definitions().queues if (row.vhost, row.name) == (live_vhost, name)
    )
    assert exported.arguments.root == arguments
    observed = live_client.queues.get(name).arguments
    assert isinstance(observed, QuorumQueueResponse)
    assert observed.model_dump(by_alias=True, exclude_unset=True) == arguments
    assert observed.member_placement_tag == exported.arguments.member_placement_tag == "az"


def test_older_broker_echoes_unfamiliar_queue_placement_tag_but_rejects_policy_key(
    live_client: RabbitMQClient, live_vhost: str, management_api: ManagementAPI
) -> None:
    if (live_client.version.major, live_client.version.minor) >= (4, 4):
        pytest.skip("tests the unfamiliar argument echoed by older RabbitMQ brokers")

    vhost_path = quote(live_vhost, safe="")
    arguments = {"x-queue-type": "quorum", "x-member-placement-tag": False}
    management_api.request("PUT", f"queues/{vhost_path}/legacy", {"durable": True, "arguments": arguments})
    queue = live_client.queues.get("legacy", disable_stats=True)
    assert isinstance(queue.arguments, QuorumQueueResponse)
    assert queue.arguments.member_placement_tag is False
    assert queue.arguments.model_dump(by_alias=True, exclude_unset=True) == arguments
    for endpoint in ("policies", "operator-policies"):
        with pytest.raises(BadRequestError, match=r"member-placement-tag.*not recognised policy settings"):
            management_api.request(
                "PUT",
                f"{endpoint}/{vhost_path}/legacy",
                {
                    "pattern": "^legacy$",
                    "priority": 10,
                    "apply-to": "queues",
                    "definition": {"member-placement-tag": "az"},
                },
            )


def test_member_placement_tag_policy_and_capture_round_trip(
    live_client: RabbitMQClient, live_vhost: str, tmp_path: Path
) -> None:
    if (live_client.version.major, live_client.version.minor) < (4, 4):
        pytest.skip("member placement tags require RabbitMQ 4.4 or later")

    live_client.policies.create(
        "placement-regular",
        PolicyRequest(
            pattern="^configured$",
            priority=10,
            apply_to=PolicyApplyTo.ALL,
            definition=PolicyDefinition(member_placement_tag="region"),
        ),
    )
    live_client.operator_policies.create(
        "placement-operator",
        OperatorPolicyRequest(
            pattern="^configured$",
            priority=10,
            apply_to=OperatorPolicyApplyTo.QUEUES,
            definition=PolicyDefinition(member_placement_tag="rack"),
        ),
    )
    live_client.queues.create("configured", QueueRequest(arguments=QuorumQueueRequest(member_placement_tag="az")))
    assert live_client.policies.get("placement-regular").definition.member_placement_tag == "region"
    assert live_client.operator_policies.get("placement-operator").definition.member_placement_tag == "rack"
    queue = wait_for(
        lambda: next(
            (
                row
                for row in live_client.queues.list_by_vhost(disable_stats=True)
                if (row.name, row.policy, row.operator_policy)
                == ("configured", "placement-regular", "placement-operator")
            ),
            None,
        ),
        "regular and operator member placement tag policy selection",
    )
    assert queue is not None and isinstance(queue.arguments, QuorumQueueResponse)
    assert queue.arguments.member_placement_tag == "az"
    assert queue.effective_policy_definition is not None
    assert queue.effective_policy_definition.member_placement_tag == "rack"

    path = tmp_path / "capture.json"
    live_client.collect_audit_capture(supplement_queue_policies=True).save(path)
    loaded = AuditCapture.load(path)
    auditor = loaded.to_auditor()
    (node,) = (row for row in auditor.topology.queues if row.id.vhost == live_vhost)
    assert node.quorum_member_placement_tag is not None
    assert node.quorum_member_placement_tag.value == "rack"
    definitions = auditor.definitions
    (declared,) = (row for row in definitions.queues if row.vhost == live_vhost)
    (regular,) = (row for row in definitions.policies if row.vhost == live_vhost)
    (operator,) = (
        row for row in definitions.parameters if row.vhost == live_vhost and row.component == "operator_policy"
    )
    assert declared.arguments.member_placement_tag == "az"
    assert regular.definition.member_placement_tag == "region"
    operator_view = operator.as_operator_policy()
    assert operator_view is not None and operator_view.definition.member_placement_tag == "rack"

    captured = json.loads(path.read_text(encoding="utf-8"))
    (observation,) = (row for row in captured["queues"] if row["vhost"] == live_vhost)
    assert observation["arguments"]["x-member-placement-tag"] == "az"
    assert observation["policy"] == "placement-regular"
    assert observation["operator_policy"] == "placement-operator"
    assert observation["effective_policy_definition"]["member-placement-tag"] == "rack"
    assert all(row["password_hash"] == "[redacted]" for row in captured["definitions"]["users"])
    output = os.getenv("RABBIT_PLACEMENT_TAG_EVIDENCE_DIR")
    if output:
        _save_placement_replay(Path(output) / "placement-tags.json", captured, live_vhost)


def _save_placement_replay(path: Path, captured: dict[str, Any], vhost: str) -> None:
    """Project one vhost from the supplemented capture."""
    definitions = captured["definitions"]
    vhost_name = "captured"
    projection = {
        key: [{**row, "vhost": vhost_name} for row in definitions[key] if row["vhost"] == vhost]
        for key in ("queues", "policies", "parameters", "exchanges", "bindings")
    }
    (queue,) = ({**row, "vhost": vhost_name} for row in captured["queues"] if row["vhost"] == vhost)
    node = queue["node"]
    node_name = "rabbit@captured-node"
    assert queue["leader"] == node and queue["members"] == queue["online"] == [node]
    queue.update(node=node_name, leader=node_name, members=[node_name], online=[node_name])
    exchanges = [{**row, "vhost": vhost_name} for row in captured["exchanges"] if row["vhost"] == vhost]
    replay = {
        "definitions": {
            **projection,
            "rabbitmq_version": captured["manifest"]["broker_version"],
            "vhosts": [{"name": vhost_name}],
        },
        "queues": [queue],
        "exchanges": exchanges,
    }
    with path.open("x", encoding="utf-8") as output:
        output.write(json.dumps(replay, indent=2, sort_keys=True) + "\n")
