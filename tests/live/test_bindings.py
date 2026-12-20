from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from rabbitmq_management_sdk import BadRequestError, ClusterAuditor
from rabbitmq_management_sdk.resources.v4.bindings.schemas.binding_request import BindingRequest
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_request import ExchangeRequest
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_request import ClassicQueueRequest, QueueRequest
from rabbitmq_management_sdk.topology import EdgeKind, NodeKind, TopicBindingCompatibilityStatus

if TYPE_CHECKING:
    from rabbitmq_management_sdk.client.rabbitmq_client import RabbitMQClient
    from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse


@pytest.mark.live
def test_topic_binding_standalone_hash_limit(live_client: RabbitMQClient, live_vhost: str) -> None:
    version = str(live_client.version)
    topic_accepts_three = {"4.2.9": True, "4.3.9": False, "4.4.2": False}[version]
    queue, destination = "work", "relay"
    live_client.queues.create(queue, QueueRequest(arguments=ClassicQueueRequest()))
    live_client.exchanges.create(destination, ExchangeRequest(type="direct"))
    live_client.exchanges.create("source.topic", ExchangeRequest(type="topic"))
    live_client.exchanges.create("source.direct", ExchangeRequest(type="direct"))

    expected: set[tuple[str, str, str, str]] = set()
    for source in ("source.topic", "source.direct"):
        for kind, name, create, read in (
            (
                NodeKind.QUEUE,
                queue,
                live_client.bindings.create_exchange_to_queue,
                live_client.bindings.list_exchange_to_queue,
            ),
            (
                NodeKind.EXCHANGE,
                destination,
                live_client.bindings.create_exchange_to_exchange,
                live_client.bindings.list_exchange_to_exchange,
            ),
        ):
            two = "a.#.b.#"
            three = "a.#.b.#.#"
            create(source, name, BindingRequest(routing_key=two))
            keys = {two}
            if source == "source.direct" or topic_accepts_three:
                create(source, name, BindingRequest(routing_key=three))
                keys.add(three)
            else:
                with pytest.raises(BadRequestError, match=r"uses 3 '#' wildcards, at most 2 are allowed") as refused:
                    create(source, name, BindingRequest(routing_key=three))
                assert refused.value.status_code == 400
            assert {binding.routing_key for binding in read(source, name)} == keys
            expected.update((source, name, kind.value, key) for key in keys)

    definitions = live_client.admin.export_definitions()
    exported = {
        (binding.source, binding.destination, binding.destination_type, binding.routing_key)
        for binding in definitions.bindings
        if binding.vhost == live_vhost
    }
    assert exported == expected
    report = ClusterAuditor(definitions).topic_binding_compatibility(target_version=version)
    captured_topic_bindings = [item for item in report.bindings if item.binding.source.vhost == live_vhost]
    assert len(captured_topic_bindings) == (4 if topic_accepts_three else 2)
    assert all(item.status is TopicBindingCompatibilityStatus.WITHIN_LIMIT for item in captured_topic_bindings)
    output = os.getenv("RABBIT_TOPIC_BINDING_EVIDENCE_DIR")
    if output and version == "4.2.9":
        _save_topic_binding_projection(Path(output) / "rmq-4.2.9-topic-bindings.json", definitions, live_vhost)


def _save_topic_binding_projection(path: Path, definitions: ClusterDefinitionsResponse, vhost: str) -> None:
    """Save only the definitions needed to replay the disposable vhost scenario."""
    rows = definitions.model_dump(mode="json", by_alias=True, exclude_unset=True)
    projection = {
        section: [{**row, "vhost": "captured"} for row in rows[section] if row["vhost"] == vhost]
        for section in ("queues", "exchanges", "bindings")
    }
    for section in ("queues", "exchanges"):
        projection[section].sort(key=lambda row: row["name"])
    projection["bindings"].sort(
        key=lambda row: (row["source"], row["destination_type"], row["destination"], row["routing_key"])
    )
    with path.open("x", encoding="utf-8") as output:
        json.dump(
            {
                **projection,
                "rabbitmq_version": definitions.rabbitmq_version,
                "vhosts": [{"name": "captured"}],
            },
            output,
            indent=2,
            sort_keys=True,
        )
        output.write("\n")


@pytest.mark.live
def test_export_and_audit_extended_headers_bindings(live_client: RabbitMQClient) -> None:
    client = live_client
    suffix = uuid4().hex
    exchange_name = f"sdk-headers-{suffix}"
    queue_name = f"sdk-headers-queue-{suffix}"
    client.exchanges.create(exchange_name, ExchangeRequest(type="headers"))
    try:
        client.queues.create(queue_name, QueueRequest(arguments=ClassicQueueRequest()))
        try:
            for match_mode in ("all-with-x", "any-with-x"):
                client.bindings.create_exchange_to_queue(
                    exchange_name,
                    queue_name,
                    BindingRequest(arguments={"x-match": match_mode, "x-region": "eu"}),
                )

            definitions = client.admin.export_definitions()
            exported_bindings = [
                binding
                for binding in definitions.bindings
                if binding.source == exchange_name and binding.destination == queue_name
            ]
            assert len(exported_bindings) == 2
            assert {binding.arguments.x_match for binding in exported_bindings} == {"all-with-x", "any-with-x"}

            auditor = ClusterAuditor(
                definitions,
                queues=client.queues.list_all(disable_stats=True),
                exchanges=client.exchanges.list_all(disable_stats=True),
            )
            edges = [
                edge
                for edge in auditor.topology.edges
                if edge.source.name == exchange_name and edge.target.name == queue_name
            ]
            assert len(edges) == 2
            assert {json.loads(edge.arguments or "{}")["x-match"] for edge in edges} == {"all-with-x", "any-with-x"}
            assert all(edge.kind == EdgeKind.BINDING and edge.routing_key == "" for edge in edges)
        finally:
            client.queues.delete(queue_name)
    finally:
        client.exchanges.delete(exchange_name)
