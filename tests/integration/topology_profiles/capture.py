"""Create a sanitized topology fixture and run probes on a fresh loopback-only broker."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import TYPE_CHECKING, cast
from urllib.parse import quote
from uuid import uuid4

from pydantic import SecretStr
from tests.integration.topology_profiles.scenario import (
    CHECKS,
    DATA,
    FANOUT_WIDTH,
    PLUGINS,
    PREFIX,
    PROBE_USER,
    RETRY_MIN_MS,
    SIZES,
    VERSIONS,
    WIDE_FANOUT_WIDTH,
    build,
)
from tests.shared.live_broker import ManagementAPI, wait_for

from rabbitmq_management_sdk import Config, RabbitMQClient
from rabbitmq_management_sdk.exceptions import APIError
from rabbitmq_management_sdk.http_adapter import factory
from rabbitmq_management_sdk.http_adapter.config import BasicAuthentication, TimeoutConfig

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.integration.topology_profiles.scenario import Row, Scenario

    from rabbitmq_management_sdk import AuditCapture

_NATIVE_PROBES = Path(__file__).parents[2] / "live"
_SHARED_MESSAGES = 24


def _write_capture(capture: AuditCapture, path: Path) -> None:
    """Publish readable fixture JSON at a new path after the SDK serializes it."""
    with TemporaryDirectory(dir=path.parent, prefix=".profile-capture-") as directory:
        staged = Path(directory) / "capture.json"
        capture.save(staged)
        data = json.loads(staged.read_text(encoding="utf-8"))
        staged.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
        path.hardlink_to(staged)


@dataclass(frozen=True)
class ClusterMember:
    """Connection settings for a member of an isolated test network."""

    name: str
    network: str
    cookie: str = field(repr=False)


def _docker(*args: str, timeout: int = 120) -> str:
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f"Disposable broker command failed: docker {args[0]} ({result.returncode})")
    return result.stdout.strip()


@contextmanager
def _broker(version: str, member: ClusterMember | None = None) -> Iterator[tuple[str, int, str, list[str]]]:
    name = member.name if member else f"rmq-sdk-profile-{uuid4().hex[:10]}"
    hostname = member.name if member else f"profile-{version.replace('.', '-')}"
    network_args = ("--network", member.network, "--env", f"RABBITMQ_ERLANG_COOKIE={member.cookie}") if member else ()
    plugins = [*PLUGINS, "rabbitmq_sharding"] if version == "4.2.9" else list(PLUGINS)
    image = f"rabbitmq:{version}-management"
    container = _docker(
        "run",
        "--rm",
        "--pull=never",
        "-d",
        "--name",
        name,
        "--hostname",
        hostname,
        *network_args,
        "--publish",
        "127.0.0.1::15672",
        "--env",
        "RABBITMQ_DEFAULT_USER=guest",
        "--env",
        "RABBITMQ_DEFAULT_PASS=guest",
        "--env",
        "RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS=-rabbit loopback_users []",
        "--health-cmd",
        "rabbitmq-diagnostics -q ping",
        "--health-interval=2s",
        "--health-retries=40",
        "--entrypoint",
        "sh",
        image,
        "-ec",
        'rabbitmq-plugins enable --offline "$@" && exec docker-entrypoint.sh rabbitmq-server',
        "sh",
        *plugins,
    )
    try:
        wait_for(
            lambda: _docker("inspect", "--format", "{{.State.Health.Status}}", container) == "healthy",
            "the disposable broker health check",
            timeout=90,
        )
        port = int(_docker("port", container, "15672/tcp").removeprefix("127.0.0.1:"))
        image_id = _docker("inspect", "--format", "{{.Image}}", container)
        enabled = _docker("exec", container, "rabbitmq-plugins", "list", "-e", "-m").splitlines()
        yield container, port, image_id, sorted(enabled)
    finally:
        _docker("stop", container, timeout=45)


def _request(api: ManagementAPI, method: str, path: str, body: Row | None = None) -> object:
    try:
        return api.request(method, path, body)
    except APIError as exc:
        raise RuntimeError(f"Broker rejected {method} /api/{path} with HTTP {exc.status_code}") from None


def _native(container: str, filename: str, variables: str) -> str:
    source = (_NATIVE_PROBES / filename).read_text(encoding="utf-8")
    return _docker("exec", container, "rabbitmqctl", "-q", "eval", variables + source, timeout=60)


def _provision(api: ManagementAPI, scenario: Scenario, version: str, container: str) -> str:
    overview = cast("Row", _request(api, "GET", "overview"))
    if overview["rabbitmq_version"] != version:
        raise RuntimeError("The fixture broker does not match the requested version")
    exchange_types = {item["name"] for item in overview["exchange_types"]}
    required = {item["type"] for item in scenario.definitions["exchanges"]}
    if missing := required - exchange_types:
        raise RuntimeError(f"The broker is missing required exchange types: {sorted(missing)}")
    _request(api, "PUT", f"users/{PROBE_USER}", {"password": "guest", "tags": ""})
    _request(api, "POST", "definitions", scenario.definitions)
    vhost = quote(CHECKS, safe="")
    grants = {"write": r"^permission\.events$", "read": r"^permission\.events$", "configure": ""}
    _request(api, "PUT", f"permissions/{vhost}/{PROBE_USER}", grants)
    _request(
        api,
        "PUT",
        f"topic-permissions/{vhost}/{PROBE_USER}",
        {"exchange": "permission.events", "write": "^accepted$", "read": "^accepted$"},
    )
    _request(api, "PUT", f"vhost-limits/{vhost}/max-queues", {"value": 100})
    _request(api, "PUT", f"vhost-limits/{vhost}/max-connections", {"value": 25})
    _request(
        api,
        "PUT",
        f"operator-policies/{vhost}/profile-operator",
        {
            "pattern": r"^profile\.quorum$",
            "apply-to": "quorum_queues",
            "priority": 1,
            "definition": {"max-length-bytes": 30_000},
        },
    )
    for shovel in scenario.shovels:
        shovel_vhost = quote(shovel["vhost"], safe="")
        name = quote(shovel["name"], safe="")
        _request(api, "PUT", f"parameters/shovel/{shovel_vhost}/{name}", {"value": shovel["value"]})
    declaration = _native(container, "check_classic_declarations.erl", f"Vhost = {json.dumps(CHECKS)}, ").splitlines()[
        -1
    ]
    expected = "accepted" if version == "4.2.9" else "denied_by_transient_nonexcl_rule"
    if declaration != expected:
        raise RuntimeError("Unexpected transient classic declaration result")
    if version == "4.3.8":
        _request(
            api,
            "PUT",
            f"queues/{vhost}/shared",
            {
                "durable": True,
                "auto_delete": False,
                "arguments": {"x-queue-type": "classic"},
            },
        )
    return declaration


def _wait_for_shovels(api: ManagementAPI, scenario: Scenario) -> int:
    expected = {(row["vhost"], row["name"]) for row in scenario.shovels}

    def running() -> bool:
        observed = cast("list[Row]", _request(api, "GET", "shovels"))
        return {(row["vhost"], row["name"]) for row in observed if row["state"] == "running"} == expected

    wait_for(running, "all configured shovels", timeout=90)
    return len(expected)


def _wait_for_policies(api: ManagementAPI) -> None:
    def selected() -> bool:
        row = cast("Row", _request(api, "GET", f"queues/{quote(CHECKS, safe='')}/profile.quorum"))
        return row.get("policy") == "profile-regular" and row.get("operator_policy") == "profile-operator"

    wait_for(selected, "regular and operator quorum policy selection", timeout=40)


def _probe_retry(api: ManagementAPI) -> bool:
    if not api.publish(CHECKS, "amq.default", "profile.quorum", "profile.retry"):
        raise RuntimeError("The quorum retry probe was not routed")
    wait_for(lambda: api.messages(CHECKS, "profile.quorum", ackmode="reject_requeue_true"), "initial quorum delivery")
    returned_at = monotonic()
    api.delivered(CHECKS, "profile.quorum", "profile.retry")
    if monotonic() - returned_at < RETRY_MIN_MS / 2_000:
        raise RuntimeError("The quorum message was redelivered before the configured delay")
    return True


def _probe_fanout(api: ManagementAPI, vhost: str, exchange: str, prefix: str, width: int) -> int:
    payload = f"profile.{exchange}"
    if not api.publish(vhost, exchange, "ignored-key", payload):
        raise RuntimeError("The fanout probe was not routed")
    for index in range(width):
        api.delivered(vhost, f"{prefix}.{index:02d}", payload)
    return width


def _probe_topic(api: ManagementAPI) -> dict[str, int]:
    queues = {"topic.literal", "topic.one", "topic.many"}
    deliveries = {}
    for key, expected in (
        ("orders.eu.created", queues),
        ("orders", {"topic.many"}),
        ("orders.us.eu.created", {"topic.many"}),
        ("billing.eu.created", set()),
    ):
        if api.publish(CHECKS, "profile.topic", key, key) != bool(expected):
            raise RuntimeError("The topic probe returned an unexpected routing result")
        for queue in sorted(expected):
            api.delivered(CHECKS, queue, key)
        if any(api.messages(CHECKS, queue) for queue in sorted(queues - expected)):
            raise RuntimeError("The topic probe delivered to an unmatched binding")
        deliveries[key] = len(expected)
    return deliveries


def _probe_shared_queue(
    api: ManagementAPI, source: tuple[str, str], sinks: tuple[tuple[str, str], ...]
) -> dict[str, int]:
    vhost, queue = source

    def consumers() -> int:
        row = cast("Row", _request(api, "GET", f"queues/{quote(vhost, safe='')}/{quote(queue, safe='')}"))
        return int(row.get("consumers", 0))

    wait_for(lambda: consumers() == len(sinks), f"all shovel consumers on {vhost}/{queue}")
    expected = Counter(f"{vhost}.{queue}.{index:02d}" for index in range(_SHARED_MESSAGES))
    for payload in expected:
        if not api.publish(vhost, "amq.default", queue, payload):
            raise RuntimeError("The shared-source probe was not routed")

    received: Counter[str] = Counter()

    def collect() -> bool:
        for target_vhost, target_queue in sinks:
            received.update(message["payload"] for message in api.messages(target_vhost, target_queue))
        return received.total() >= expected.total()

    wait_for(collect, f"shared-source deliveries from {vhost}/{queue}")
    collect()
    if received != expected:
        raise RuntimeError("The shared-source probe did not deliver each test message once across its sinks")
    return {"consumers": consumers(), "delivered": received.total()}


def _probe_competition(api: ManagementAPI) -> dict[str, dict[str, int]]:
    west, central, east = (PREFIX + role for role in ("region-a", "region-b", "region-c"))
    return {
        "two_cross_vhost": _probe_shared_queue(
            api, (west, "compete.source"), ((central, "compete.sink"), (east, "compete.sink"))
        ),
        "two_local": _probe_shared_queue(
            api, (CHECKS, "shared.work"), ((CHECKS, "shared.left"), (CHECKS, "shared.right"))
        ),
        "three_cross_vhost": _probe_shared_queue(
            api,
            (central, "shared.work"),
            ((west, "shared.remote"), (CHECKS, "shared.remote"), (east, "shared.remote")),
        ),
    }


def _probe(api: ManagementAPI, container: str, version: str, profile: str) -> dict[str, object]:
    routing = PREFIX + "routing"
    if not api.publish(
        routing,
        "route.direct",
        "orders.eu.created",
        "profile.headers",
        headers={"format": "json", "region": "eu", "x-demo": "yes"},
    ):
        raise RuntimeError("The internal headers relay did not route a matching message")
    for mode in ("all", "any", "all-with-x", "any-with-x"):
        api.delivered(routing, f"headers.{mode}", "profile.headers")
    direct = _native(
        container,
        "check_permission_operations.erl",
        f'Vhost = "{routing}", Username = "guest", Operations = [{{"basic.publish", "route.headers", "", ""}}], ',
    )
    if "operation-results refused" not in direct.splitlines():
        raise RuntimeError("The broker did not refuse direct publication to the internal relay")
    if not api.publish(
        PREFIX + "region-a", "pipeline.in", "demo.route", "profile.pipeline", headers={"format": "json"}
    ):
        raise RuntimeError("The terminating shovel-path probe was not routed")
    api.delivered(PREFIX + "region-c", "pipeline.q", "profile.pipeline")
    if not api.publish(PREFIX + "fallback", "fallback.primary", "unmatched", "profile.fallback"):
        raise RuntimeError("The alternate-exchange probe was not routed")
    api.delivered(PREFIX + "fallback", "fallback.plq", "profile.fallback")
    if not api.publish(PREFIX + "deadletter", "retry.in", "retry", "profile.dead-letter"):
        raise RuntimeError("The dead-letter probe was not routed")
    wait_for(
        lambda: api.messages(PREFIX + "deadletter", "work.quorum", ackmode="reject_requeue_false"),
        "TTL dead-letter delivery",
    )
    message = api.delivered(PREFIX + "deadletter", "poison.plq", "profile.dead-letter")
    deaths = message["properties"]["headers"]["x-death"]
    if {(death["queue"], death["reason"]) for death in deaths} != {
        ("retry.wait", "expired"),
        ("work.quorum", "rejected"),
    }:
        raise RuntimeError("The broker did not report the expected dead-letter reasons")
    # An authenticated probe sends only to the terminating permission exchange.
    commands = (
        '[{"basic.publish", "permission.events", "", "accepted"},'
        '{"basic.publish", "permission.events", "", "other"},'
        '{"basic.consume", "", "permission.events", ""},'
        '{"queue.bind", "permission.events", "permission.events", "accepted"},'
        '{"queue.bind", "permission.events", "permission.events", "other"}]'
    )
    observed = _native(
        container,
        "check_permission_operations.erl",
        f'Vhost = "{CHECKS}", Username = "{PROBE_USER}", Operations = {commands}, ',
    )
    prefix = "operation-results "
    (outcomes,) = [line.removeprefix(prefix).split() for line in observed.splitlines() if line.startswith(prefix)]
    if outcomes != ["accepted", "refused", "accepted", "accepted", "refused"]:
        raise RuntimeError("The native AMQP permission probe returned unexpected outcomes")
    fanout = {"profile": _probe_fanout(api, CHECKS, "profile.fanout", "fanout", FANOUT_WIDTH)}
    if profile == "extreme-topology":
        fanout["wide"] = _probe_fanout(api, PREFIX + "performance", "wide.fanout", "wide", WIDE_FANOUT_WIDTH)
    return {
        "cross_vhost_delivery": True,
        "alternate_delivery": True,
        "dead_letter_delivery": True,
        "internal_relay_delivery": True,
        "internal_direct_publish_refused": True,
        "permission_outcomes": outcomes,
        "delayed_retry_observed": _probe_retry(api) if version == "4.3.8" else None,
        "fanout_deliveries": fanout,
        "topic_deliveries": _probe_topic(api),
        "competing_deliveries": _probe_competition(api),
    }


def _capture(version: str, profile: str, output: Path) -> None:
    directory = output / version / profile
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "audit-capture.json"
    if path.exists() or (directory / "provenance.json").exists():
        raise RuntimeError("Fixture already exists. Use a fresh output directory to recapture.")
    scenario = build(version, profile)
    with _broker(version) as (container, port, image, plugins):
        config = Config(host="127.0.0.1", port=port, username="guest", password=SecretStr("guest"))
        headers = {"Authorization": BasicAuthentication(username="guest", password="guest").auth_header}
        adapter = factory.create_adapter(
            "127.0.0.1", port=port, timeout=TimeoutConfig(read=120), default_headers=headers
        )
        try:
            api = ManagementAPI(adapter)
            declaration = _provision(api, scenario, version, container)
            running = _wait_for_shovels(api, scenario)
            _wait_for_policies(api)
            with RabbitMQClient(config) as client:
                capture = client.collect_audit_capture(page_size=500)
            # Probe after the quiescent capture so message activity does not change the saved evidence.
            probes = _probe(api, container, version, profile)
        finally:
            adapter.close()
    topology = capture.to_auditor().topology
    if capture.manifest.broker_version != version or len(topology.nodes) != SIZES[profile]:
        raise RuntimeError(
            f"Unexpected capture version or node count: {capture.manifest.broker_version}, {len(topology.nodes)}"
        )
    _write_capture(capture, path)
    provenance = {
        "broker_version": version,
        "docker_image_id": image,
        "enabled_plugins": plugins,
        "source_profile": profile,
        "nodes": len(topology.nodes),
        "edges": len(topology.edges),
        "shovels_running": running,
        "transient_queue_outcome": declaration,
        "live_probes": probes,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    (directory / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
    print(f"{version} {profile}: {len(topology.nodes)} nodes, {len(topology.edges)} edges, {running} running shovels")


def main() -> None:
    """Build the selected profiles on local Docker images."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=VERSIONS, action="append")
    parser.add_argument("--profile", choices=SIZES, action="append")
    parser.add_argument("--output", type=Path, default=DATA)
    options = parser.parse_args()
    for version in options.version or VERSIONS:
        for profile in options.profile or SIZES:
            _capture(version, profile, options.output)


if __name__ == "__main__":
    main()
