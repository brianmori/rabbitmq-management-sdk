"""Shared factories for topology parser tests."""

from types import MappingProxyType
from typing import Any

from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse
from rabbitmq_management_sdk.topology.models import NodeId, NodeKind
from rabbitmq_management_sdk.topology.policy_routes import UserPolicySelections


def _response(**overrides: object) -> ClusterDefinitionsResponse:
    """Build a minimal validated definitions response."""
    base: dict[str, Any] = {
        "users": [],
        "vhosts": [],
        "permissions": [],
        "topic_permissions": [],
        "global_parameters": [],
        "parameters": [],
        "policies": [],
        "queues": [],
        "exchanges": [],
        "bindings": [],
    }
    base.update(overrides)
    return ClusterDefinitionsResponse.model_validate(base)


def _vhost(name: str, default_queue_type: str | None = "classic") -> dict[str, object]:
    """Build a vhost definition."""
    return {
        "name": name,
        "description": "",
        "tags": [],
        "metadata": {"description": "", "tags": [], "default_queue_type": default_queue_type},
    }


def _queue(name: str, vhost: str, **arguments: object) -> dict[str, object]:
    """Build a queue definition."""
    return {"name": name, "vhost": vhost, "durable": True, "auto_delete": False, "arguments": arguments}


def _observed_queue(name: str, vhost: str, **overrides: object) -> QueueResponse:
    """Build a quorum queue observation, optionally overriding wire fields."""
    data: dict[str, object] = {
        "name": name,
        "vhost": vhost,
        "durable": True,
        "auto_delete": False,
        "exclusive": False,
        "type": "quorum",
        "node": "rabbit@a",
        "state": "running",
        "arguments": {"x-queue-type": "quorum"},
    }
    data.update(overrides)
    return QueueResponse.model_validate(data)


def _exchange(name: str, vhost: str, type_: str = "direct", **arguments: object) -> dict[str, object]:
    """Build an exchange definition."""
    return {
        "name": name,
        "vhost": vhost,
        "type": type_,
        "durable": True,
        "auto_delete": False,
        "internal": False,
        "arguments": arguments,
    }


def _policy(
    name: str,
    pattern: str,
    apply_to: str,
    priority: int | float,
    *,
    vhost: str = "t",
    definition: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build a user policy definition."""
    return {
        "vhost": vhost,
        "name": name,
        "pattern": pattern,
        "apply-to": apply_to,
        "priority": priority,
        "definition": definition or {},
    }


def _operator_parameter(
    name: str, vhost: str = "t", *, apply_to: str = "queues", definition: dict[str, object] | None = None
) -> dict[str, object]:
    """Build an operator-policy parameter with a broker-style pattern."""
    return {
        "component": "operator_policy",
        "vhost": vhost,
        "name": name,
        "value": {"pattern": "(?<broker_only>ignored)", "apply-to": apply_to, "definition": definition or {}},
    }


def _binding(
    source: str,
    destination: str,
    routing_key: str = "",
    *,
    vhost: str = "v",
    destination_type: str = "queue",
    arguments: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build a binding definition with explicit wire keys."""
    return {
        "vhost": vhost,
        "source": source,
        "destination": destination,
        "destination_type": destination_type,
        "routing_key": routing_key,
        "arguments": arguments or {},
    }


def _policy_selections(
    *,
    vhost: str,
    name: str,
    kind: NodeKind,
    policy_name: str | None,
    cluster_id: str | None = None,
) -> UserPolicySelections:
    """Build observed user-policy selection evidence."""
    return MappingProxyType(
        {
            NodeId(cluster_id=cluster_id, vhost=vhost, name=name, kind=kind): policy_name,
        }
    )


def _shovel_param(name: str, vhost: str, **value: object) -> dict[str, object]:
    """Build a shovel parameter definition."""
    return {"vhost": vhost, "component": "shovel", "name": name, "value": value}
