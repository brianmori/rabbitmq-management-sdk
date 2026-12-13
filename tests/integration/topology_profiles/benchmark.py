"""Measure saved topology profiles on either RabbitMQ version without a broker."""

from __future__ import annotations

import argparse
import hashlib
import json
from statistics import median
from time import perf_counter
from typing import TYPE_CHECKING

from tests.integration.topology_profiles.scenario import DATA, SIZES, VERSIONS

from rabbitmq_management_sdk import AuditCapture

if TYPE_CHECKING:
    from pathlib import Path


def _run(path: Path, size: int, cap: int) -> tuple[float, float, float]:
    started = perf_counter()
    auditor = AuditCapture.load(path).to_auditor()
    loaded = perf_counter()
    cyclic = auditor.cyclic_components()
    partitioned = perf_counter()
    report = auditor.audit(max_cycles=cap)
    finished = perf_counter()

    extreme = size == SIZES["extreme-topology"]
    structural = 16_077 if extreme else 12
    candidates = 9 if extreme else 8
    assert len(auditor.topology.nodes) == size
    assert len(cyclic) == (14 if extreme else 12)
    assert len(report.structural_cycles.cycles) == (structural if cap == 0 else min(cap, structural))
    assert len(report.message_loop_candidates.cycles) == (candidates if cap == 0 else min(cap, candidates))
    return loaded - started, partitioned - loaded, finished - partitioned


def main() -> None:
    """Run fresh offline replays and report median times by phase."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=VERSIONS, action="append")
    parser.add_argument("--profile", choices=SIZES, action="append")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--max-cycles", type=int, default=256)
    options = parser.parse_args()
    if options.runs < 1 or options.max_cycles < 0:
        parser.error("--runs must be positive and --max-cycles nonnegative")
    for version in options.version or VERSIONS:
        for profile in options.profile or SIZES:
            directory = DATA / version / profile
            path = directory / "audit-capture.json"
            provenance = json.loads((directory / "provenance.json").read_bytes())
            assert hashlib.sha256(path.read_bytes()).hexdigest() == provenance["sha256"]
            timings = [_run(path, SIZES[profile], options.max_cycles) for _ in range(options.runs)]
            print(f"{version} {profile} ({SIZES[profile]:,} nodes)")
            for label, samples in zip(
                ("load and build", "cyclic components", "audit"), zip(*timings, strict=True), strict=True
            ):
                print(f"  {label}: median {median(samples):.3f}s")


if __name__ == "__main__":
    main()
