"""Verify a quorum leader transition separately on three disposable brokers."""

from __future__ import annotations

import argparse
import hashlib
import json
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from pydantic import SecretStr
from tests.integration.topology_profiles.capture import ClusterMember, _broker, _docker, _request, _write_capture
from tests.integration.topology_profiles.scenario import DATA, VERSIONS
from tests.shared.live_broker import ManagementAPI, wait_for

from rabbitmq_management_sdk import Config, QueueRequest, QuorumQueueRequest, RabbitMQClient
from rabbitmq_management_sdk.exceptions import TransportError
from rabbitmq_management_sdk.http_adapter import factory
from rabbitmq_management_sdk.http_adapter.config import BasicAuthentication, TimeoutConfig

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.integration.topology_profiles.scenario import Row

    from rabbitmq_management_sdk import AuditCapture

_QUEUE = "failover.work"


@contextmanager
def _client(port: int) -> Iterator[tuple[RabbitMQClient, ManagementAPI]]:
    config = Config(host="127.0.0.1", port=port, username="guest", password=SecretStr("guest"))
    auth = BasicAuthentication(username="guest", password="guest").auth_header
    adapter = factory.create_adapter(
        "127.0.0.1", port=port, timeout=TimeoutConfig(read=45), default_headers={"Authorization": auth}, max_retries=0
    )
    try:
        with RabbitMQClient(config) as client:
            yield client, ManagementAPI(adapter)
    finally:
        adapter.close()


def _queue_status(api: ManagementAPI) -> Row:
    try:
        return cast("Row", _request(api, "GET", f"queues/%2F/{_QUEUE}"))
    except TransportError:
        return {}


def _leader(api: ManagementAPI, online: int, *, exclude: str | None = None) -> str | None:
    row = _queue_status(api)
    leader = row.get("leader")
    if isinstance(leader, str) and leader != exclude and len(row.get("online", [])) == online:
        return leader
    return None


def _assert_resilience(capture: AuditCapture, margin: int) -> None:
    result = next(q for q in capture.to_auditor().quorum_resilience().queues if q.queue.id.name == _QUEUE)
    if result.required_majority != 2 or result.observed_failure_margin != margin:
        raise RuntimeError("The saved capture did not retain the expected quorum majority and margin")


def _verify(version: str, at: Path) -> None:
    at.mkdir(parents=True, exist_ok=True)
    if any(at.iterdir()):
        raise RuntimeError("Failover fixture already exists. Use a fresh output directory to recapture.")
    network = f"rmq-sdk-quorum-{uuid4().hex[:8]}"
    cookie = uuid4().hex
    names = tuple(f"{network}-{suffix}" for suffix in ("a", "b", "c"))
    with ExitStack() as disposable:
        _docker("network", "create", network)
        disposable.callback(_docker, "network", "rm", network)
        brokers = {
            f"rabbit@{name}": disposable.enter_context(_broker(version, ClusterMember(name, network, cookie)))
            for name in names
        }
        first, *peers = brokers.values()
        for container, _, _, _ in peers:
            _docker("exec", container, "rabbitmqctl", "join_cluster", f"rabbit@{names[0]}")
        with _client(first[1]) as (client, api):
            client.queues.create(_QUEUE, QueueRequest(arguments=QuorumQueueRequest(quorum_initial_group_size=3)))
            original = wait_for(lambda: _leader(api, 3), "three online quorum members", timeout=60)
            if original is None:
                raise RuntimeError("No original quorum leader")
            before = client.collect_audit_capture()
            if not api.publish("/", "amq.default", _QUEUE, "before-leader-stop"):
                raise RuntimeError("Could not publish before stopping the leader")
            wait_for(lambda: _queue_status(api).get("messages_ready") == 1, "the replicated message")
        _docker("exec", brokers[original][0], "rabbitmqctl", "stop_app")
        survivor = next(info for name, info in brokers.items() if name != original)
        with _client(survivor[1]) as (client, api):
            successor = wait_for(
                lambda: _leader(api, 2, exclude=original), "a new leader on a surviving broker", timeout=60
            )
            after = client.collect_audit_capture()
            api.delivered("/", _QUEUE, "before-leader-stop")
            if not api.publish("/", "amq.default", _QUEUE, "after-leader-stop"):
                raise RuntimeError("Could not publish after the leader was replaced")
            api.delivered("/", _QUEUE, "after-leader-stop")
    _assert_resilience(before, 1)
    _assert_resilience(after, 0)
    _write_capture(before, at / "before.json")
    _write_capture(after, at / "after.json")
    provenance = {
        "broker_version": version,
        "docker_image_id": first[2],
        "enabled_plugins": first[3],
        "operation": "rabbitmqctl stop_app on the observed quorum leader",
        "original_leader": original,
        "successor": successor,
        "messages_delivered": 2,
        "sha256": {
            name: hashlib.sha256((at / name).read_bytes()).hexdigest() for name in ("before.json", "after.json")
        },
    }
    (at / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
    print(f"{version} quorum failover: three members, new leader, both messages delivered")


def main() -> None:
    """Run the failover probe for the selected broker version or both."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=VERSIONS, action="append")
    parser.add_argument("--output", type=Path, default=DATA)
    options = parser.parse_args()
    for version in options.version or VERSIONS:
        _verify(version, options.output / version / "quorum-failover")


if __name__ == "__main__":
    main()
