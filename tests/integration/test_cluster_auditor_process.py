"""Verify safe public topology analysis across a spawned process boundary."""

from __future__ import annotations

import json
import multiprocessing
import pickle
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast

import pytest
from tests.shared.parser_fixtures import _binding, _exchange, _queue, _response, _shovel_param, _vhost

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.topology import (
    ConfigurationEvidence,
    ConfigurationSource,
    NodeId,
    NodeKind,
    StreamRetentionStatus,
)

if TYPE_CHECKING:
    from multiprocessing.connection import Connection

    from rabbitmq_management_sdk.topology import (
        ClusterTopology,
        CycleSearchResult,
        DeadLetterCoverage,
        DirectDependencyInventory,
        ExchangeRoutingCoverage,
        PermissionExposureReport,
        QueueLimits,
        QueueTypeInventory,
        ShovelSafety,
        StronglyConnectedComponent,
    )

    type _AnalysisResults = tuple[
        tuple[StronglyConnectedComponent, ...],
        CycleSearchResult,
        QueueTypeInventory,
        tuple[DeadLetterCoverage, ...],
        tuple[ExchangeRoutingCoverage, ...],
        DirectDependencyInventory,
        tuple[QueueLimits, ...],
        tuple[ShovelSafety, ...],
        PermissionExposureReport,
    ]

pytestmark = pytest.mark.integration

_WORKER_SCRIPT = """
import pickle
import sys

from rabbitmq_management_sdk import ClusterAuditor

topology = pickle.loads(sys.stdin.buffer.read())
auditor = ClusterAuditor.from_topology(topology)
exposure = auditor.permission_exposure()
assert exposure.by_principal["writer"].captured_topic_wildcard_count == 1
result = (
    auditor.strongly_connected_components(),
    auditor.structural_cycles(),
    auditor.queue_type_inventory(),
    auditor.dead_letter_coverage(),
    auditor.exchange_routing_coverage(),
    auditor.direct_dependency_inventory(),
    auditor.queue_limits(),
    auditor.shovel_safety(),
    exposure,
)
sys.stdout.buffer.write(pickle.dumps(result, protocol=pickle.HIGHEST_PROTOCOL))
"""


def test_spawned_process_preserves_topology_analysis_results() -> None:
    """Canonical topology transfer must preserve analysis and vhost metadata."""
    definitions = _response(
        rabbitmq_version="4.3.8",
        global_parameters=[{"name": "internal_cluster_id", "value": "captured-cluster"}],
        permissions=[{"user": "writer", "vhost": "audit", "configure": "", "write": ".*", "read": ""}],
        topic_permissions=[{"user": "writer", "vhost": "audit", "exchange": "", "write": "", "read": ".*"}],
        vhosts=[_vhost("audit"), _vhost("empty", "quorum")],
        queues=[
            _queue("cycle-queue", "audit", **{"x-dead-letter-exchange": "cycle-exchange", "x-message-ttl": 1000}),
        ],
        exchanges=[_exchange("cycle-exchange", "audit")],
        parameters=[
            _shovel_param(
                "copy",
                "audit",
                **{
                    "src-uri": "amqp:///audit",
                    "src-queue": "cycle-queue",
                    "dest-uri": "amqps://archive.example/audit",
                    "dest-queue": "archive",
                },
            )
        ],
        bindings=[
            {
                "source": "cycle-exchange",
                "vhost": "audit",
                "destination": "cycle-queue",
                "destination_type": "queue",
                "routing_key": "",
                "arguments": {},
            }
        ],
    )
    source_auditor = ClusterAuditor(definitions)
    expected = (
        source_auditor.strongly_connected_components(),
        source_auditor.structural_cycles(),
        source_auditor.queue_type_inventory(),
        source_auditor.dead_letter_coverage(),
        source_auditor.exchange_routing_coverage(),
        source_auditor.direct_dependency_inventory(),
        source_auditor.queue_limits(),
        source_auditor.shovel_safety(),
        source_auditor.permission_exposure(),
    )

    completed = subprocess.run(
        [sys.executable, "-c", _WORKER_SCRIPT],
        input=pickle.dumps(source_auditor.topology, protocol=pickle.HIGHEST_PROTOCOL),
        capture_output=True,
        check=False,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    actual = cast(
        "_AnalysisResults",
        pickle.loads(completed.stdout),
    )

    assert actual == expected


def _read_stream_retention(topology: ClusterTopology, sender: Connection) -> None:
    with sender:
        sender.send(ClusterAuditor.from_topology(topology).stream_retention())


def test_spawned_process_reads_stream_initial_offset_after_capture_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arguments = {
        "x-queue-type": "stream",
        "x-max-age": "2h",
        "x-max-length-bytes": 2_000_000,
    }
    definitions = {
        "rabbitmq_version": "4.4.2",
        "global_parameters": [{"name": "internal_cluster_id", "value": "captured-cluster"}],
        "vhosts": [_vhost("audit")],
        "exchanges": [_exchange("incoming", "audit")],
        "bindings": [_binding("incoming", "events", "", vhost="audit")],
        "policies": [],
        "parameters": [],
    }

    def load(offset: int) -> ClusterAuditor:
        queue = _queue("events", "audit", **{**arguments, "x-stream-initial-offset": offset})
        observed = {**queue, "type": "stream", "node": "rabbit@fixture", "state": "running"}
        with TemporaryDirectory(dir=tmp_path) as directory:
            root = Path(directory)
            definitions_path = root / "defs.json"
            queues_path = root / "queues.json"
            exchanges_path = root / "exchanges.json"
            definitions_path.write_text(json.dumps({**definitions, "queues": [queue]}), encoding="utf-8")
            queues_path.write_text(json.dumps([observed]), encoding="utf-8")
            exchanges_path.write_text("[]", encoding="utf-8")
            return ClusterAuditor.from_files(definitions_path, queues_path=queues_path, exchanges_path=exchanges_path)

    auditor = load(9007199254740993)
    other = load(0)
    topology = auditor.topology
    expected = auditor.stream_retention()
    (row,) = expected
    (other_row,) = other.stream_retention()
    assert other.topology.all_node_ids == topology.all_node_ids
    assert other.topology.edges == topology.edges
    assert row.stream_max_age_ms == other_row.stream_max_age_ms
    assert row.stream_max_age_ms.value == 7_200_000
    assert row.stream_max_length_bytes == other_row.stream_max_length_bytes
    assert row.stream_max_length_bytes.value == 2_000_000
    assert row.status == other_row.status == StreamRetentionStatus.CONFIGURED
    assert not list(tmp_path.iterdir())

    # Pytest's importlib mode doesn't add the repository root to the worker's import path.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    with receiver, sender:
        process = context.Process(target=_read_stream_retention, args=(topology, sender))
        process.start()
        sender.close()
        try:
            assert receiver.poll(10), "Spawned topology reader did not return a result"
            assert receiver.recv() == expected
            process.join(10)
            assert process.exitcode == 0
        finally:
            if process.is_alive():
                process.terminate()
                process.join()
            process.close()

    assert other.topology != topology
    assert row.queue == NodeId("audit", "events", NodeKind.QUEUE, "captured-cluster")
    assert set(row.stream_initial_offset.evidence) == {
        ConfigurationEvidence(ConfigurationSource.QUEUE_ARGUMENT, "x-stream-initial-offset", 9007199254740993),
        ConfigurationEvidence(ConfigurationSource.OBSERVED_QUEUE_ARGUMENT, "x-stream-initial-offset", 9007199254740993),
    }
