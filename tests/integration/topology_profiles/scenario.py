"""Build the same named topology profiles on both RabbitMQ releases."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from itertools import pairwise, permutations
from pathlib import Path
from typing import Any, Literal

ROOT = Path(__file__).resolve().parent
SEED = ROOT.parent / "rmq-4.3" / "complex-topology" / "full-export-definitions.json"
DATA = ROOT / "captures"
VERSIONS = ("4.2.9", "4.3.8")
SIZES = {"complex-topology": 1_000, "extreme-topology": 5_000}
PREFIX = "topology-demo."
CHECKS = PREFIX + "fixture-checks"
PROBE_USER = "profile-probe"
RETRY_MIN_MS = 1_800
FANOUT_WIDTH = 32
WIDE_FANOUT_WIDTH = 96
SPECIAL_TYPES = ("x-consistent-hash", "x-jms-topic", "x-local-random", "x-modulus-hash", "x-random", "x-recent-history")
PLUGINS = (
    "rabbitmq_management",
    "rabbitmq_shovel",
    "rabbitmq_shovel_management",
    "rabbitmq_consistent_hash_exchange",
    "rabbitmq_jms_topic_exchange",
    "rabbitmq_random_exchange",
    "rabbitmq_recent_history_exchange",
)

type Row = dict[str, Any]


@dataclass
class Scenario:
    definitions: dict[str, list[Row]]
    shovels: list[Row] = field(default_factory=list)

    def exchange(self, vhost: str, name: str, kind: str) -> str:
        self.definitions["exchanges"].append(
            {"vhost": vhost, "name": name, "type": kind, "durable": True, "auto_delete": False, "arguments": {}}
        )
        return name

    def queue(self, vhost: str, name: str, kind: str = "classic", **arguments: object) -> str:
        if kind == "quorum":
            arguments["x-quorum-initial-group-size"] = 1
        self.definitions["queues"].append(
            {
                "vhost": vhost,
                "name": name,
                "durable": True,
                "auto_delete": False,
                "arguments": {"x-queue-type": kind, **arguments},
            }
        )
        return name

    def bind(
        self,
        vhost: str,
        source: str,
        destination: str,
        key: str = "",
        *,
        kind: Literal["queue", "exchange"] = "queue",
        arguments: Row | None = None,
    ) -> None:
        self.definitions["bindings"].append(
            {
                "vhost": vhost,
                "source": source,
                "destination": destination,
                "destination_type": kind,
                "routing_key": key,
                "arguments": arguments or {},
            }
        )

    def add_vhost(self, role: str) -> str:
        vhost = PREFIX + role
        self.definitions["vhosts"].append({"name": vhost, "metadata": {"default_queue_type": "classic"}})
        return vhost

    def shovel(
        self,
        vhost: str,
        name: str,
        source: tuple[str, str],
        destination: tuple[str, str],
        *,
        destination_kind: Literal["queue", "exchange"] = "queue",
    ) -> None:
        self.shovels.append(
            {
                "vhost": vhost,
                "name": name,
                "component": "shovel",
                "value": {
                    "src-uri": f"amqp:///{source[0]}",
                    "src-queue": source[1],
                    "src-predeclared": True,
                    "src-prefetch-count": 1,
                    "dest-uri": f"amqp:///{destination[0]}",
                    f"dest-{destination_kind}": destination[1],
                    "dest-predeclared": True,
                    "ack-mode": "on-confirm",
                },
            }
        )


def _seed() -> Scenario:
    exported: Row = json.loads(SEED.read_bytes())
    definitions = {"vhosts": [row for row in exported["vhosts"] if row["name"].startswith(PREFIX)]}
    names = {row["name"] for row in definitions["vhosts"]}
    for section in ("queues", "exchanges", "bindings", "policies"):
        definitions[section] = [row for row in exported[section] if row["vhost"] in names]
    shovels = [row for row in exported["parameters"] if row["vhost"] in names and row["component"] == "shovel"]
    return Scenario(definitions, shovels)


def _edge_cases(scenario: Scenario, version: str) -> None:
    vhost = scenario.add_vhost("fixture-checks")
    relay = next(row for row in scenario.definitions["exchanges"] if row["name"] == "route.headers")
    relay["internal"] = True
    for kind in SPECIAL_TYPES:
        exchange = scenario.exchange(vhost, f"special.{kind}", kind)
        queue = scenario.queue(vhost, f"special.{kind}.sink")
        arguments = {"rjms_erlang_selector": "true."} if kind == "x-jms-topic" else None
        scenario.bind(vhost, exchange, queue, "1" if kind == "x-consistent-hash" else "", arguments=arguments)

    for source, target in (("a", "b"), ("b", "a")):
        queue = scenario.queue(vhost, f"local-shovel.{source}")
        scenario.shovel(vhost, f"local-shovel.{source}", (vhost, queue), (vhost, f"local-shovel.{target}"))
    permission = scenario.exchange(vhost, "permission.events", "topic")
    scenario.bind(vhost, permission, scenario.queue(vhost, permission), "accepted")
    scenario.queue(vhost, "retained.events", "stream", **{"x-max-age": "1h", "x-max-length-bytes": 10_000_000})
    scenario.queue(vhost, "default.sink")
    scenario.queue(vhost, "default.dlx", **{"x-dead-letter-exchange": "", "x-dead-letter-routing-key": "default.sink"})
    settings: Row = {"x-consumer-timeout": 120_000, "x-delivery-limit": 7, "x-max-length-bytes": 40_000}
    if version == "4.3.8":
        settings |= {
            "x-delayed-retry-type": "all",
            "x-delayed-retry-min": RETRY_MIN_MS,
            "x-delayed-retry-max": 4_000,
            "x-consumer-disconnected-timeout": 60_000,
        }
    scenario.queue(vhost, "profile.quorum", "quorum", **settings)
    scenario.definitions["policies"].append(
        {
            "vhost": vhost,
            "name": "profile-regular",
            "pattern": r"^profile\.quorum$",
            "apply-to": "quorum_queues",
            "priority": 1,
            "definition": {"max-length-bytes": 60_000, "message-ttl": 120_000},
        }
    )


def _shovel_paths(scenario: Scenario) -> None:
    west, central, east, diagnostics = (PREFIX + role for role in ("region-a", "region-b", "region-c", "diagnostics"))
    control = PREFIX + "control"
    ring = tuple((vhost, scenario.queue(vhost, "ring4.work")) for vhost in (west, central, east, diagnostics))
    for suffix, source, destination in zip("abcd", ring, (*ring[1:], ring[0]), strict=True):
        scenario.shovel(control, f"ring4.{suffix}", source, destination)

    local = (CHECKS, scenario.queue(CHECKS, "shared.work"))
    for lane in ("left", "right"):
        sink = scenario.queue(CHECKS, f"shared.{lane}")
        scenario.shovel(CHECKS, f"shared.local.{lane}", local, (CHECKS, sink))

    remote = (central, scenario.queue(central, "shared.work"))
    route = scenario.exchange(west, "shared.dispatch", "fanout")
    scenario.bind(west, route, scenario.queue(west, "shared.remote"))
    scenario.shovel(control, "shared.remote.a", remote, (west, route), destination_kind="exchange")
    for suffix, vhost in (("b", CHECKS), ("c", east)):
        sink = scenario.queue(vhost, "shared.remote")
        scenario.shovel(vhost, f"shared.remote.{suffix}", remote, (vhost, sink))


def _routing_cases(scenario: Scenario) -> None:
    fanout = scenario.exchange(CHECKS, "profile.fanout", "fanout")
    for index in range(FANOUT_WIDTH):
        scenario.bind(CHECKS, fanout, scenario.queue(CHECKS, f"fanout.{index:02d}"))
    scenario.bind(CHECKS, fanout, "fanout.00", "parallel")

    topic = scenario.exchange(CHECKS, "profile.topic", "topic")
    for name, key in (("literal", "orders.eu.created"), ("one", "orders.*.created"), ("many", "orders.#")):
        scenario.bind(CHECKS, topic, scenario.queue(CHECKS, f"topic.{name}"), key)


def _application(scenario: Scenario, vhost: str, workload: str, index: int) -> None:
    name = f"{workload}.{index:03d}"
    if workload == "orders":
        exchange = scenario.exchange(vhost, name, "direct")
        scenarios = (("created", "quorum"), ("updated", "classic"), ("refund", "classic"))
    elif workload == "notifications":
        exchange = scenario.exchange(vhost, name, "fanout")
        scenarios = (("email", "classic"), ("sms", "classic"), ("webhook", "classic"))
    else:
        exchange = scenario.exchange(vhost, name, "topic")
        scenarios = (("audit", "stream"), ("billing", "quorum"), ("orders", "classic"))
    for role, kind in scenarios:
        queue = scenario.queue(vhost, f"{name}.{role}", kind)
        scenario.bind(vhost, exchange, queue, role + ".#" if workload == "events" else role)


def _stress_cases(scenario: Scenario) -> None:
    path = scenario.add_vhost("performance")
    chain = [scenario.exchange(path, f"deep.{i:03d}", "fanout") for i in range(768)]
    for source, target in pairwise(chain):
        scenario.bind(path, source, target, kind="exchange")
    scenario.bind(path, chain[-1], scenario.queue(path, "deep.end"))
    dense = [scenario.exchange(path, f"dense.{i}", "fanout") for i in range(8)]
    for source, target in permutations(dense, 2):
        scenario.bind(path, source, target, kind="exchange")
    hub = scenario.exchange(path, "wide.fanout", "fanout")
    for i in range(WIDE_FANOUT_WIDTH):
        scenario.bind(path, hub, scenario.queue(path, f"wide.{i:02d}"))
    for i in range(64):
        exchange = scenario.exchange(path, f"ring.{i:02d}", "fanout")
        queue = scenario.queue(path, f"ring.{i:02d}", **{"x-dead-letter-exchange": f"ring.{(i + 1) % 64:02d}"})
        scenario.bind(path, exchange, queue)


def build(version: str, profile: str) -> Scenario:
    """Return broker declarations and shovels for a version and graph size."""
    scenario = _seed()
    _edge_cases(scenario, version)
    _shovel_paths(scenario)
    _routing_cases(scenario)
    if profile == "extreme-topology":
        _stress_cases(scenario)
    applications = {role: scenario.add_vhost(role) for role in ("orders", "notifications", "events")}
    # Reserve the broker's log exchange, the referenced default exchange, and the native queue probe's queue.
    used = sum(len(scenario.definitions[key]) for key in ("queues", "exchanges")) + len(scenario.shovels) + 3
    groups, remainder = divmod(SIZES[profile] - used, 4)
    for index in range(groups):
        role = tuple(applications)[index % len(applications)]
        _application(scenario, applications[role], role, index)
    for index in range(remainder):
        scenario.queue(applications["orders"], f"parking.{index}")
    scenario.definitions["permissions"] = [
        {"user": "guest", "vhost": vhost["name"], "configure": ".*", "write": ".*", "read": ".*"}
        for vhost in scenario.definitions["vhosts"]
    ]
    return scenario
