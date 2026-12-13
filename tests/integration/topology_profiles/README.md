# RabbitMQ topology profiles

Use [captures/](captures) for the cross-version demos, benchmarks, and quorum
failover runs. [replay/](replay) holds fixed Management API fixtures for focused
regressions, including [4.2.9 listing variants](replay/4.2.9/README.md) and the
[4.3.8 demo](replay/4.3.8/README.md) that seeds the generated profiles.

Each profile comes from a fresh RabbitMQ 4.2.9 or 4.3.8 Management API broker.
Both versions run the same named routing cases. The four single-node profiles
have identical node identities and directed routes for each profile, with
version-specific queue declarations and observations.

| Profile | Nodes | Edges | Cyclic components | Message-loop candidates |
| --- | ---: | ---: | ---: | ---: |
| `complex-topology` | 1,000 | 770 | 12 | 8 |
| `extreme-topology` | 5,000 | 4,065 | 14 | 9 |

Queues, exchanges, and shovels count as graph nodes. The complex profile
extends the [historical demo](replay/4.3.8/README.md) with
order processing, notifications, and event-stream workloads. The extreme
profile also has a 768-hop exchange route, 96-target fanout, a dense group of
eight exchanges, and a 128-hop dead-letter ring. It has 16,077 elementary
cycles in total. The bounded benchmark caps structural cycles at 256 by
default and still reports all nine message-loop candidates.

## What the profiles exercise

| Scenario | Evidence |
| --- | --- |
| Direct, topic, headers, fanout, internal and default exchanges, parallel bindings | Fanout to 32 targets in both profiles and 96 in the extreme profile, literal and wildcard topic matches, four headers match modes, and the implicit route by queue name |
| Classic, quorum and stream queues | Queue inventory, quorum membership, byte and TTL limits, and stream retention |
| Alternate and dead-letter exchanges | Routing before and after a primary miss, dangling references, TTL expiry, rejection, and policy overrides |
| Exchange, alternate, dead-letter, and shovel cycles | Same-vhost cycles, shovel rings across two, three, and four vhosts, and a mixed alternate/dead-letter/shovel cycle |
| Shovels | Running status, terminating cross-vhost delivery, three competing-source groups, and endpoint evidence from unresolved failover and locality cases |
| Ordinary and topic grants | Synthetic principals, exact grants, vhost caps, and native publish, consume, and bind outcomes matched against offline analysis |
| Policy selection | A quorum queue with selected regular and operator policies plus a conflicting queue argument, and historical DLX and alternate cases |
| Specialized exchanges | Broker acceptance and captured bindings for all six types, with unresolved routing where the SDK lacks exchange-specific semantics |

Loop queues stay empty. After each capture, the generator sends messages on
terminating shovel, alternate, and dead-letter paths. Probes also exercise
allowed and refused AMQP operations against synthetic grants. The 4.3.8 probe
requeues a quorum message and verifies delayed redelivery.
The broker includes the internal headers relay in exchange observations.
The live probe confirms delivery through it with all four headers match
modes and refusal when a client publishes to the relay directly.

The fanout probe verifies one copy in every sink, including the queue with
two bindings to the same exchange. The topic probe tests a literal key,
`*` for one word, `#` for zero or more words, and an unmatched key.

Three cases exercise competing shovels. Two shovels share
`region-a/compete.source` and deliver to different vhosts. Two local shovels
share `fixture-checks/shared.work`. Three shovels share `region-b/shared.work`
and publish through a mix of queue and exchange destinations. Replay keeps
the identically named queues in separate groups. The live probe observes
two or three consumers as appropriate and checks that the combined sinks
receive each of 24 test messages once. It allows the broker to choose the
distribution among sinks.

Both profiles enable Management, Shovel, Shovel Management, and the packaged
specialized exchange plugins. The 4.2.9 profile enables `rabbitmq_sharding`
for `x-modulus-hash`. RabbitMQ 4.3.8 provides that type in core. The fixtures
use fresh Khepri defaults. They do not switch on deprecated queue behavior to
make the versions look alike. Each run probes a non-durable, non-exclusive
classic queue through AMQP. RabbitMQ 4.2.9 accepts it and 4.3.8 rejects it. A
durable declaration for the same identity then fills the 4.3.8 profile.
RabbitMQ 4.2.9 captures legacy channel-timeout settings. RabbitMQ 4.3.8
captures quorum retry and queue-owned timeout settings including the
connection-loss timeout. The fixtures are evidence for the SDK scenarios
listed here. Other plugins, failure modes, and protocols have their own test
requirements. [RabbitMQ 4.3 changes](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.0/release-notes/4.3.0.md).

## Replay, benchmark, and recapture

Run from the repository root after the [development setup](../../../CONTRIBUTING.md#local-development-setup).

```sh
UV_PYTHON=3.12 uv run pytest tests/integration/test_topology_profiles.py
UV_PYTHON=3.12 uv run python -m tests.integration.topology_profiles.benchmark --runs 3
UV_PYTHON=3.12 uv run python -m tests.integration.topology_profiles.benchmark --max-cycles 0
```

The benchmark times fresh load and graph construction, cyclic component
partitioning, and the full offline audit. Use `--version` and `--profile` to
select a target. Results depend on the hardware and have no pass/fail timing
threshold.

The Docker images `rabbitmq:4.2.9-management` and `rabbitmq:4.3.8-management`
must be available locally. The generators start disposable containers with
dynamically assigned loopback-only Management API ports and remove them on
exit. Use a fresh `--output` directory. The scripts preserve existing captures.

```sh
UV_PYTHON=3.12 uv run python -m tests.integration.topology_profiles.capture --output /tmp/rmq-profiles-new
UV_PYTHON=3.12 uv run python -m tests.integration.topology_profiles.quorum_failover --output /tmp/rmq-profiles-new
```

## Analyze a saved profile

For a UI or tool that takes three files, open the profile folder and load
`full-export-definitions.json`, `queues.json`, and `exchanges.json` from that
same folder. All three files are ready to use from the repository checkout.

| RabbitMQ | 1,000-node profile | 5,000-node profile |
| --- | --- | --- |
| 4.2.9 | [complex-topology](captures/4.2.9/complex-topology) | [extreme-topology](captures/4.2.9/extreme-topology) |
| 4.3.8 | [complex-topology](captures/4.3.8/complex-topology) | [extreme-topology](captures/4.3.8/extreme-topology) |

Use the same three files for the [file-based SDK audit](../../../docs/topology-auditing.md#audit-from-files).

```python
from pathlib import Path

from rabbitmq_management_sdk import ClusterAuditor

profile = Path("tests/integration/topology_profiles/captures/4.3.8/complex-topology")
auditor = ClusterAuditor.from_files(
    profile / "full-export-definitions.json",
    queues_path=profile / "queues.json",
    exchanges_path=profile / "exchanges.json",
)
report = auditor.audit(max_cycles=256)
```

Each profile stores the three response files once. `manifest.json` retains the
pagination, capture window, and version evidence. The tests and benchmark
reconstruct the saved-bundle JSON temporarily, verify its SHA-256 against
`provenance.json`, and load it through `AuditCapture`. The recapture tool
writes the standalone files, manifest, and provenance together.

The SDK sanitizes user password hashes and URIs. Each `provenance.json`
records the image ID, enabled plugins, native probe results, and the capture
hash. Review sanitization and replay before promoting a new profile.

The generators write compact capture JSON. To inspect one exchange locally,
filter the saved capture with `jq`.

```sh
jq '.[] | select(.name == "profile.fanout")' \
  tests/integration/topology_profiles/captures/4.3.8/complex-topology/exchanges.json
```

The separate `quorum-failover` bundle uses three peers. Its live probe stops
the elected queue leader gracefully, observes a replacement with two online
members, and verifies delivery of messages published before and after the
transition. The before and after captures retain the placements. Cluster
generation uses an isolated Docker network and does not alter the four
single-node profiles.
