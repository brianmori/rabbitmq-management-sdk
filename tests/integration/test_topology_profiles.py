"""Replay the complete, broker-generated topology profiles on both releases."""

from __future__ import annotations

import hashlib
import json
from itertools import product
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import pytest
from tests.integration.topology_profiles.profile_files import load_profile, save_profile
from tests.integration.topology_profiles.scenario import (
    CHECKS,
    DATA,
    PREFIX,
    PROBE_USER,
    RETRY_MIN_MS,
    SIZES,
    SPECIAL_TYPES,
    VERSIONS,
)

from rabbitmq_management_sdk import AuditCapture, ClusterAuditor
from rabbitmq_management_sdk.topology import (
    ConfigurationStatus,
    EdgeKind,
    NodeKind,
    PermissionOperationBatch,
    PermissionOperationQuestion,
    PermissionOperationStatus,
    RoutingUncertainty,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module", params=list(product(VERSIONS, SIZES)), ids="/".join)
def profile(request: pytest.FixtureRequest) -> tuple[str, str, AuditCapture]:
    version, name = request.param
    return version, name, load_profile(DATA / version / name)


def test_standalone_files_preserve_complete_profile(profile: tuple[str, str, AuditCapture], tmp_path: Path) -> None:
    version, name, capture = profile
    fixture = DATA / version / name
    assert not (fixture / "audit-capture.json").exists()

    separate = ClusterAuditor.from_files(
        fixture / "full-export-definitions.json",
        queues_path=fixture / "queues.json",
        exchanges_path=fixture / "exchanges.json",
    )
    assert separate.topology == capture.to_auditor().topology

    provenance = json.loads((fixture / "provenance.json").read_bytes())
    recaptured = tmp_path / "profile"
    save_profile(capture, recaptured, provenance)
    assert {file.name for file in recaptured.iterdir()} == {
        "manifest.json",
        "full-export-definitions.json",
        "queues.json",
        "exchanges.json",
        "provenance.json",
    }
    for file in recaptured.iterdir():
        assert json.loads(file.read_bytes()) == json.loads((fixture / file.name).read_bytes())
    assert load_profile(recaptured).manifest == capture.manifest
    with pytest.raises(FileExistsError, match="Profile directory already exists"):
        save_profile(capture, recaptured, provenance)


def test_complete_capture_and_native_provenance(profile: tuple[str, str, AuditCapture]) -> None:
    version, name, capture = profile
    at = DATA / version / name
    evidence = json.loads((at / "provenance.json").read_bytes())
    assert evidence["docker_image_id"].startswith("sha256:")
    assert {"rabbitmq_management", "rabbitmq_shovel", "rabbitmq_shovel_management"} <= set(evidence["enabled_plugins"])
    assert ("rabbitmq_sharding" in evidence["enabled_plugins"]) == (version == "4.2.9")
    assert capture.manifest.scope == "cluster" and capture.manifest.broker_version == version
    assert capture.manifest.broker_version_source == "definitions"
    assert evidence["broker_version"] == version and evidence["source_profile"] == name
    assert evidence["nodes"] == SIZES[name] and evidence["shovels_running"] == 24
    assert evidence["transient_queue_outcome"] == (
        "accepted" if version == "4.2.9" else "denied_by_transient_nonexcl_rule"
    )
    assert evidence["live_probes"] == {
        "cross_vhost_delivery": True,
        "alternate_delivery": True,
        "dead_letter_delivery": True,
        "internal_relay_delivery": True,
        "internal_direct_publish_refused": True,
        "permission_outcomes": ["accepted", "refused", "accepted", "accepted", "refused"],
        "delayed_retry_observed": True if version == "4.3.8" else None,
        "fanout_deliveries": {"profile": 32, "wide": 96} if name == "extreme-topology" else {"profile": 32},
        "topic_deliveries": {"orders.eu.created": 3, "orders": 1, "orders.us.eu.created": 1, "billing.eu.created": 0},
        "competing_deliveries": {
            "two_cross_vhost": {"consumers": 2, "delivered": 24},
            "two_local": {"consumers": 2, "delivered": 24},
            "three_cross_vhost": {"consumers": 3, "delivered": 24},
        },
    }
    for key, listing in (("queues", capture.manifest.queues), ("exchanges", capture.manifest.exchanges)):
        assert sum(page.item_count for page in listing.pages) == len(json.loads((at / f"{key}.json").read_bytes()))
        assert len(listing.pages) > 1 or (key == "exchanges" and name == "complex-topology")
    definitions = json.loads((at / "full-export-definitions.json").read_bytes())
    assert {row["password_hash"] for row in definitions["users"]} == {"[redacted]"}
    for row in definitions["parameters"]:
        if row["component"] != "shovel":
            continue
        for side in ("src-uri", "dest-uri"):
            uris = row["value"][side]
            for uri in uris if isinstance(uris, list) else [uris]:
                assert urlsplit(uri).username is None and urlsplit(uri).password is None


def test_routing_cycles_keep_local_and_cross_vhost_paths(profile: tuple[str, str, AuditCapture]) -> None:
    _, name, capture = profile
    auditor = capture.to_auditor()
    extreme = name == "extreme-topology"
    assert (len(auditor.topology.nodes), len(auditor.topology.edges)) == (SIZES[name], 4_065 if extreme else 770)
    assert {q.queue_type for q in auditor.topology.queues} == {"classic", "quorum", "stream"}
    assert {e.exchange_type for e in auditor.topology.exchanges} >= set(SPECIAL_TYPES)
    relay = next(e for e in auditor.topology.exchanges if e.id.name == "route.headers")
    assert (relay.id, "headers", True) in auditor.topology.observed_exchange_attributes
    report = auditor.audit(max_cycles=256)
    assert len(auditor.cyclic_components()) == (14 if extreme else 12)
    assert len(report.structural_cycles.cycles) == (256 if extreme else 12)
    assert report.structural_cycles.truncated is extreme
    assert any({edge.kind for edge in cycle.edges} == {EdgeKind.BINDING} for cycle in report.structural_cycles.cycles)
    loops = report.message_loop_candidates.cycles
    assert len(loops) == (9 if extreme else 8)
    assert not report.message_loop_candidates.truncated
    assert any({edge.kind for edge in cycle.edges} == {EdgeKind.DEAD_LETTER, EdgeKind.BINDING} for cycle in loops)
    assert len(report.cross_vhost_shovels) == 19
    assert {edge.target.name for edge in report.dangling_edges} == {"missing.alternate", "missing.dlx"}
    dlx = next(row for row in report.dead_letter_coverage if row.queue.id.name == "default.dlx")
    assert [target.name for target in dlx.destinations] == ["default.sink"]
    specialized = next(row for row in report.exchange_routing_coverage if row.exchange.id.name == "special.x-random")
    assert any(issue.reason == RoutingUncertainty.UNSUPPORTED_ROUTING_SEMANTICS for issue in specialized.issues)
    if extreme:
        assert any(len(cycle) == 128 for cycle in loops)
        hub = next(row for row in report.fanout_exchange_bindings if row.exchange.id.name == "wide.fanout")
        assert hub.queue_count == 96
        deep = next(row for row in report.exchange_routing_coverage if row.exchange.id.name == "deep.000")
        assert [target.name for target in deep.destinations] == ["deep.end"]


def test_live_grants_and_version_specific_configuration_replay(profile: tuple[str, str, AuditCapture]) -> None:
    version, _, capture = profile
    auditor = capture.to_auditor()
    questions = (
        PermissionOperationQuestion(PROBE_USER, CHECKS, "basic.publish", "permission.events", routing_key="accepted"),
        PermissionOperationQuestion(PROBE_USER, CHECKS, "basic.publish", "permission.events", routing_key="other"),
        PermissionOperationQuestion(PROBE_USER, CHECKS, "basic.consume", queue="permission.events"),
        PermissionOperationQuestion(
            PROBE_USER, CHECKS, "queue.bind", "permission.events", "permission.events", "accepted"
        ),
        PermissionOperationQuestion(
            PROBE_USER, CHECKS, "queue.bind", "permission.events", "permission.events", "other"
        ),
    )
    batch = PermissionOperationBatch("amqp091", "rabbit_auth_backend_internal", questions)
    assert [row.status for row in auditor.explain_permission_operations(batch)] == [
        PermissionOperationStatus.PASS,
        PermissionOperationStatus.FAIL,
        PermissionOperationStatus.PASS,
        PermissionOperationStatus.PASS,
        PermissionOperationStatus.FAIL,
    ]
    publications = auditor.publication_reachability(
        PermissionOperationBatch(batch.protocol, batch.authorization_backend, questions[:2])
    )
    assert [queue.name for queue in publications[0].reachable_queues] == ["permission.events"]
    assert not publications[1].reachable_queues
    limits = next(row for row in auditor.vhost_permissions_inventory().vhosts if row.vhost == CHECKS)
    assert (limits.max_queues.value, limits.max_connections.value) == (100, 25)
    retention = next(row for row in auditor.stream_retention() if row.queue.name == "retained.events")
    assert (retention.stream_max_age_ms.value, retention.stream_max_length_bytes.value) == (3_600_000, 10_000_000)
    quorum = next(
        row.configuration for row in auditor.quorum_delivery_configuration() if row.queue.name == "profile.quorum"
    )
    assert quorum.delivery_limit.value == 7
    legacy = next(row for row in auditor.topology.queues if row.id.vhost == CHECKS and row.id.name == "shared")
    if version == "4.2.9":
        assert quorum.delayed_retry_type.status == ConfigurationStatus.NOT_APPLICABLE
        assert (
            next(row for row in auditor.definitions.queues if row.name == "profile.quorum").arguments.consumer_timeout
            == 120_000
        )
        assert legacy.durable is False
    else:
        assert (quorum.delayed_retry_type.value, quorum.delayed_retry_min.value) == ("all", RETRY_MIN_MS)
        assert (quorum.consumer_timeout.value, quorum.consumer_disconnected_timeout.value) == (120_000, 60_000)
        assert legacy.durable is True
    configured = next(row.configuration for row in auditor.queue_limits() if row.queue.name == "profile.quorum")
    assert (configured.max_length_bytes.value, configured.message_ttl_ms.value) == (30_000, 120_000)


def test_named_shovel_rings_and_shared_sources(profile: tuple[str, str, AuditCapture]) -> None:
    _, _, capture = profile
    auditor = capture.to_auditor()
    loops = auditor.message_loop_candidates().cycles
    rings = {
        frozenset(node.name for node in cycle.nodes if node.kind == NodeKind.SHOVEL): (
            len(cycle),
            {node.vhost.removeprefix(PREFIX) for node in cycle.nodes if node.kind != NodeKind.SHOVEL},
            {edge.kind for edge in cycle.edges},
        )
        for cycle in loops
        if any(node.kind == NodeKind.SHOVEL for node in cycle.nodes)
    }
    binding_and_shovel = {EdgeKind.BINDING, EdgeKind.SHOVEL}
    assert rings == {
        frozenset({"local-shovel.a", "local-shovel.b"}): (4, {"fixture-checks"}, {EdgeKind.SHOVEL}),
        frozenset({"shovel2.ab", "shovel2.ba"}): (6, {"region-a", "region-b"}, binding_and_shovel),
        frozenset({"shovel3.ab", "shovel3.bc", "shovel3.ca"}): (
            9,
            {"region-a", "region-b", "region-c"},
            binding_and_shovel,
        ),
        frozenset({"ring4.a", "ring4.b", "ring4.c", "ring4.d"}): (
            8,
            {"region-a", "region-b", "region-c", "diagnostics"},
            {EdgeKind.SHOVEL},
        ),
        frozenset({"complex.ab", "complex.ba"}): (11, {"region-a", "region-b"}, set(EdgeKind)),
    }

    groups = {
        (row.queue.vhost.removeprefix(PREFIX), row.queue.name): {
            (shovel.id.vhost.removeprefix(PREFIX), shovel.id.name) for shovel in row.shovels
        }
        for row in auditor.competing_shovel_consumers()
    }
    assert groups == {
        ("fixture-checks", "shared.work"): {
            ("fixture-checks", "shared.local.left"),
            ("fixture-checks", "shared.local.right"),
        },
        ("region-a", "compete.source"): {("control", "compete.ab"), ("region-c", "compete.ac")},
        ("region-b", "shared.work"): {
            ("control", "shared.remote.a"),
            ("fixture-checks", "shared.remote.b"),
            ("region-c", "shared.remote.c"),
        },
    }


def test_distinct_fanout_targets_and_topic_word_matching(profile: tuple[str, str, AuditCapture]) -> None:
    _, _, capture = profile
    auditor = capture.to_auditor()
    fanout = next(row for row in auditor.fanout_exchange_bindings() if row.exchange.id.name == "profile.fanout")
    assert fanout.queue_count == 32
    assert sum(edge.source == fanout.exchange.id for edge in auditor.topology.edges) == 33
    for key, expected in (
        ("orders.eu.created", {"topic.literal", "topic.one", "topic.many"}),
        ("orders", {"topic.many"}),
        ("orders.us.eu.created", {"topic.many"}),
        ("billing.eu.created", set()),
    ):
        route = next(
            row for row in auditor.exchange_routing_coverage(routing_key=key) if row.exchange.id.name == "profile.topic"
        )
        assert {queue.name for queue in route.destinations} == expected
        assert not route.issues


def _paths(auditor: ClusterAuditor) -> set[tuple[object, ...]]:
    return {
        (
            edge.kind,
            edge.source.vhost,
            edge.source.name,
            edge.source.kind,
            edge.target.vhost,
            edge.target.name,
            edge.target.kind,
            edge.routing_key,
            edge.arguments,
        )
        for edge in auditor.topology.edges
    }


@pytest.mark.parametrize("name", SIZES)
def test_same_routes_on_both_broker_versions(name: str) -> None:
    before, after = (load_profile(DATA / version / name).to_auditor() for version in VERSIONS)
    assert _paths(before) == _paths(after)
    assert {(node.id.vhost, node.id.name, node.id.kind) for node in before.topology.nodes} == {
        (node.id.vhost, node.id.name, node.id.kind) for node in after.topology.nodes
    }


@pytest.mark.parametrize("version", VERSIONS)
def test_quorum_majority_replay_after_leader_stop(version: str) -> None:
    directory = DATA / version / "quorum-failover"
    provenance = json.loads((directory / "provenance.json").read_bytes())
    assert provenance["broker_version"] == version and provenance["messages_delivered"] == 2
    assert provenance["original_leader"] != provenance["successor"]

    for filename, leader, online, margin in (
        ("before.json", provenance["original_leader"], 3, 1),
        ("after.json", provenance["successor"], 2, 0),
    ):
        path = directory / filename
        assert hashlib.sha256(path.read_bytes()).hexdigest() == provenance["sha256"][filename]
        capture = AuditCapture.load(path)
        assert capture.manifest.broker_version == version
        (result,) = capture.to_auditor().quorum_resilience().queues
        placement = result.queue.quorum_placement
        assert placement is not None and placement.leader == leader
        assert placement.members is not None and len(placement.members) == 3
        assert placement.online_members is not None and len(placement.online_members) == online
        assert result.required_majority == 2 and result.observed_failure_margin == margin
        assert result.observed_online_majority is True
