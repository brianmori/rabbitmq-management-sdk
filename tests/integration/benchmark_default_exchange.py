"""Time routing contracts and DLX coverage for distinct default-exchange keys.

Run this command from the repository root.

    UV_PYTHON=3.12 uv run --locked python tests/integration/benchmark_default_exchange.py
"""

from __future__ import annotations

import argparse
from platform import python_version
from statistics import median
from time import perf_counter

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import (
    DeadLetterCoverageStatus,
    NodeId,
    NodeKind,
    RoutingCondition,
    RoutingContract,
    RoutingVerdict,
)


def workload(size: int) -> tuple[ClusterAuditor, tuple[RoutingContract, ...]]:
    """Build one classic queue and one exact destination contract per key."""
    vhost = "benchmark"
    names = tuple(f"queue-{index:04d}" for index in range(size))
    definitions = ClusterDefinitionsResponse.model_validate(
        {
            "rabbitmq_version": "4.3.8",
            "global_parameters": [{"name": "internal_cluster_id", "value": "benchmark"}],
            "vhosts": [{"name": vhost, "metadata": {"default_queue_type": "classic"}}],
            "queues": [
                {
                    "name": name,
                    "vhost": vhost,
                    "durable": True,
                    "auto_delete": False,
                    "arguments": {"x-dead-letter-exchange": "", "x-dead-letter-routing-key": name},
                }
                for name in names
            ],
            "policies": [],
            "parameters": [],
            "bindings": [],
        }
    )
    auditor = ClusterAuditor(definitions)
    # The parser supplies the default exchange because each DLX references it.
    origin = NodeId(vhost, "", NodeKind.EXCHANGE, auditor.cluster_id)
    assert origin in auditor.topology.nodes_by_id
    contracts = tuple(
        RoutingContract(
            name, origin, name, (RoutingCondition.exactly({NodeId(vhost, name, NodeKind.QUEUE, auditor.cluster_id)}),)
        )
        for name in names
    )
    return auditor, contracts


def run_once(auditor: ClusterAuditor, contracts: tuple[RoutingContract, ...]) -> tuple[float, float]:
    """Time each analysis independently and verify both results afterward."""
    started = perf_counter()
    results = auditor.evaluate_routing_contracts(contracts)
    contract_seconds = perf_counter() - started

    started = perf_counter()
    coverage = auditor.dead_letter_coverage()
    dlx_seconds = perf_counter() - started

    assert len(results) == len(coverage) == len(contracts)
    assert all(result.verdict == RoutingVerdict.SATISFIED for result in results)
    assert all(
        row.status == DeadLetterCoverageStatus.DESTINATION_POSSIBLE and row.destinations == (row.queue.id,)
        for row in coverage
    )
    return contract_seconds, dlx_seconds


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=7, help="Number of timed runs per workload.")
    options = parser.parse_args()
    if options.runs < 1:
        parser.error("--runs must be positive")

    print(f"Python {python_version()}, {options.runs} timed runs per size")
    print(f"{'Queues':>6} {'Contracts (ms)':>16} {'DLX coverage (ms)':>18}")
    for size in (250, 500, 1_000, 2_000):
        auditor, contracts = workload(size)
        run_once(auditor, contracts)
        samples = [run_once(auditor, contracts) for _ in range(options.runs)]
        contract_times, dlx_times = zip(*samples, strict=True)
        print(f"{size:6d} {median(contract_times) * 1_000:16.2f} {median(dlx_times) * 1_000:18.2f}")


if __name__ == "__main__":
    main()
