"""Verify a quorum leader transition separately on three disposable brokers."""

from __future__ import annotations

import argparse
import hashlib
import json
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from pydantic import SecretStr
from tests.integration.topology_profiles.capture import ClusterMember, _broker, _docker, _request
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
_INITIAL_GROUP_SIZE = 3
_GROUP_SIZE_WIRE_KEY = "x-quorum-initial-group-size"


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


def _leader(api: ManagementAPI, members: set[str], online: set[str]) -> str | None:
    row = _queue_status(api)
    leader = row.get("leader")
    if (
        isinstance(leader, str)
        and leader in online
        and sorted(row.get("members") or ()) == sorted(members)
        and sorted(row.get("online") or ()) == sorted(online)
    ):
        return leader
    return None


def _assert_resilience(capture: AuditCapture, version: str, leader: str, members: set[str], online: set[str]) -> None:
    if capture.manifest.broker_version != version:
        raise RuntimeError("The failover capture did not retain the requested broker version")
    auditor = capture.to_auditor()
    (result,) = auditor.quorum_resilience().queues
    placement = result.queue.quorum_placement
    if (
        result.queue.id.name != _QUEUE
        or placement is None
        or placement.leader != leader
        or set(placement.members or ()) != members
        or set(placement.online_members or ()) != online
    ):
        raise RuntimeError("The saved capture did not retain the observed quorum placement")
    (declaration,) = (queue for queue in auditor.definitions.queues if queue.name == _QUEUE and queue.vhost == "/")
    if declaration.arguments.quorum_initial_group_size != _INITIAL_GROUP_SIZE:
        raise RuntimeError("The saved declaration did not retain the explicit quorum initial group size")
    if (
        result.required_majority != 2
        or result.observed_online_majority is not True
        or result.observed_failure_margin != len(online) - 2
    ):
        raise RuntimeError("The saved capture did not retain the expected quorum majority and margin")


def _verify(version: str, at: Path) -> None:
    if at.exists():
        raise FileExistsError(f"Failover fixture already exists: {at}")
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
        members = set(brokers)
        first, *peers = brokers.values()
        if any(peer[2:] != first[2:] for peer in peers):
            raise RuntimeError("The disposable brokers do not share the same image and enabled plugins")
        for container, _, _, _ in peers:
            _docker("exec", container, "rabbitmqctl", "join_cluster", f"rabbit@{names[0]}")
        with _client(first[1]) as (client, api):
            client.queues.create(
                _QUEUE, QueueRequest(arguments=QuorumQueueRequest(initial_cluster_size=_INITIAL_GROUP_SIZE))
            )
            original = wait_for(
                lambda: _leader(api, members, members), "three distinct online quorum members", timeout=60
            )
            if original is None:
                raise RuntimeError("No original quorum leader")
            if _queue_status(api)["arguments"].get(_GROUP_SIZE_WIRE_KEY) != _INITIAL_GROUP_SIZE:
                raise RuntimeError("The broker did not echo x-quorum-initial-group-size=3")
            before = client.collect_audit_capture()
            _assert_resilience(before, version, original, members, members)
            if not api.publish("/", "amq.default", _QUEUE, "before-leader-stop"):
                raise RuntimeError("Could not publish before stopping the leader")
            wait_for(lambda: _queue_status(api).get("messages_ready") == 1, "the replicated message")
            if _leader(api, members, members) != original:
                raise RuntimeError("The original leader or membership changed before the stop")
        _docker("exec", brokers[original][0], "rabbitmqctl", "stop_app")
        online = members - {original}
        survivor = next(info for name, info in brokers.items() if name in online)
        with _client(survivor[1]) as (client, api):
            successor = wait_for(
                lambda: _leader(api, members, online), "a new leader with the other two members online", timeout=60
            )
            if successor is None:
                raise RuntimeError("No surviving quorum leader")
            after = client.collect_audit_capture()
            _assert_resilience(after, version, successor, members, online)
            before_id, after_id = before.manifest.cluster_id, after.manifest.cluster_id
            if before_id and after_id and before_id != after_id:
                raise RuntimeError("The failover captures have conflicting cluster IDs")
            first_delivery = api.delivered("/", _QUEUE, "before-leader-stop")
            if not api.publish("/", "amq.default", _QUEUE, "after-leader-stop"):
                raise RuntimeError("Could not publish after the leader was replaced")
            second_delivery = api.delivered("/", _QUEUE, "after-leader-stop")
    provenance: dict[str, object] = {
        "broker_version": version,
        "docker_image_id": first[2],
        "enabled_plugins": first[3],
        "operation": "rabbitmqctl stop_app on the observed quorum leader",
        "original_leader": original,
        "successor": successor,
        "initial_group_size": _INITIAL_GROUP_SIZE,
        "messages_delivered": 2,
        "delivered_payloads": [first_delivery["payload"], second_delivery["payload"]],
    }
    _save_failover(at, before, after, provenance)
    print(f"{version} quorum failover: three members, new leader, both messages delivered")


def _save_failover(at: Path, before: AuditCapture, after: AuditCapture, provenance: dict[str, object]) -> None:
    at.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=at.parent, prefix=".quorum-failover-") as temporary:
        staging = Path(temporary) / "capture"
        staging.mkdir()
        before.save(staging / "before.json")
        after.save(staging / "after.json")
        provenance["sha256"] = {
            name: hashlib.sha256((staging / name).read_bytes()).hexdigest() for name in ("before.json", "after.json")
        }
        (staging / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
        if at.exists():
            raise FileExistsError(f"Failover fixture already exists: {at}")
        staging.rename(at)


def main() -> None:
    """Run the failover probe for the selected broker versions or all pins."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=VERSIONS, action="append")
    parser.add_argument("--output", type=Path, default=DATA)
    options = parser.parse_args()
    for version in options.version or VERSIONS:
        _verify(version, options.output / version / "quorum-failover")


if __name__ == "__main__":
    main()
