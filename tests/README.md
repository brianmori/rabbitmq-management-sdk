# Test suite

Run the non-live suite and static checks with an explicit Python version:

```bash
UV_PYTHON=3.12 just check
UV_PYTHON=3.12 just test
```

Run the complete live suite on disposable RabbitMQ 4.2.9, 4.3.9, and 4.4.2 brokers:

```bash
UV_PYTHON=3.12 just test-live
```

The version-specific recipes are `just test-live-rmq42`,
`just test-live-rmq43`, and `just test-live-rmq44`. They supply test credentials and remove their broker,
network, and volumes afterward. Direct live pytest runs use the environment
and `.env`; use a disposable broker. The live tests publish and consume test
messages and create and remove resources.

Saved capture versions identify the source brokers. Replay tests load those
fixtures directly, including ones captured on older patch releases.

## What each layer proves

| Location | Responsibility |
| --- | --- |
| `unit/` | Model invariants, request validation, client lifetime, retry behavior, parser rules, and graph algorithms on small inputs |
| `integration/` | Actual manager/adapter calls against mocked HTTP, SDK exception boundaries, encoded paths, pagination, and real captured response formats |
| `live/` | Broker acceptance, SDK-created resource read-back and deletion, actual message routing, and topology analysis of freshly imported resources |
| `shared/` | Small input builders, explicit complex-scenario expectations, and bounded HTTP message helpers |

Similar cases across layers are intentional when they test different contracts.
For example, a request model may raise `pydantic.ValidationError` directly,
while malformed data returned through a manager must raise an SDK exception.
Keep both cases. Also retain the independent brute-force cycle tests, broker
version captures, and both statistics/no-statistics response variants.

`unit/test_resource_models.py` checks the request/response naming boundary,
literal argument-map round trips, strict Python/JSON/TypeAdapter validation,
existing-instance revalidation, and the explicit `from_fields()` factory.
`integration/test_topology_argument_maps.py`
checks the same captured evidence through HTTP, files, and in-memory topology
construction. Python-name response dumps opt in with `by_name=True`; captured
argument dictionaries always retain exact wire keys.

Prefer extending an existing parameter matrix when inputs share a contract.
Keep separate tests when the failure boundary, scope, provenance, or expected
behavior differs. A test should assert observable behavior; an unconditional
mock success or a live call without result assertions adds little coverage.

## Resource-manager tests

Quorum retry and timeout configuration is covered by the queue/policy model
and manager suites, `integration/test_quorum_configuration_captures.py`, and
`live/test_quorum_configuration.py`. The retry and queue-owned timeout cases
run on 4.3.9 and 4.4.2.
The [historical 4.3.8 bundle](integration/quorum-configuration/4.3.8/README.md)
and [4.4.2 evidence guide](integration/quorum-configuration/4.4.2/README.md)
document capture scope, sanitization, and the opt-in capture hooks.

`unit/test_parser_topology.py` checks every retry selector through queue
arguments and selected policy, with and without a DLX cycle. The settings
preserve graph identities, route edges, and cycle paths while retaining the
new configuration attributes. They do not create redelivery self-edges or
suppress cycle candidates. The focused capture suite also loads
the 4.3.8 and 4.4.2 definitions projections through
`ClusterAuditor.from_files()` and verifies graph identity, routes, and cycles.

Quorum delivery audit values and resolution are covered by `unit/test_models.py`
and `unit/test_quorum_configuration.py`. Both focused bundles include
selected regular and operator policies and effective policy definitions.
Replay tests check source evidence and resolved settings through the auditor facade.
`live/test_quorum_audit.py` runs on all three brokers and checks when the limit
counts acquisitions or failures. It changes a policy on an existing queue,
checks audit evidence, then uses bounded failed returns and an isolated
parking queue to verify the running limit. The 4.3 and 4.4 configuration
cases also verify retry precedence and timeout read-back. Global timeout defaults
remain unknown when uncaptured.

Mocked tests call the manager method under test and inspect the exact HTTP
method, encoded path, request count, and significant wire fields. The exception
matrix verifies the specific SDK class, public base exception, retained cause,
and error metadata in the same cases.

Live manager tests use minimal scenarios. The dead-letter test creates a DLX,
work queue, parking queue, and binding through SDK managers, reads the settings
back, rejects a message, verifies parking delivery, and verifies deletion. It
needs no routing loop. Shovel manager tests verify a running worker and actual
delivery for both AMQP 0-9-1 and AMQP 1.0 before checking deletion.
The on-confirm rejection regression uses prefetch one and traces negative
publisher confirmations for the test shovel through `RABBIT_TEST_CONTAINER`.
The destination stays full until the test observes the source's terminal
disposition. The probe reports a confirmation count and scopes tracing to
the disposable worker.

## Live fixture ownership

`tests/conftest.py` provides immutable, session-scoped connection settings and
a cluster-scoped client fixture. Importing or collecting the suite does not
create broker resources.

`live/conftest.py` provides explicit fixtures:

- `vhost_factory(request)` creates a uniquely named vhost, registering its
  cleanup before creation. Teardown opens a fresh admin client to delete the
  vhost. Pass `None` for the default `VhostRequest`.
- `live_vhost` provides one such vhost.
- `live_client` owns a client scoped to `live_vhost` and closes it before the
  vhost is removed.
- `management_api` owns a module-scoped adapter for publishing/getting test
  messages and other broker evidence outside the SDK resource API.

There is no autouse vhost setup and no dependency on shared `test-src` or
`test-dst` resources. Tests that manage their own special vhost names retain
their explicit cleanup. Suppress only an expected already-absent resource
during cleanup; other cleanup failures should remain visible.

## Topology fixtures

The [cross-version topology profiles](integration/topology_profiles/README.md)
provide complete sanitized 1,000-node and 5,000-node captures on RabbitMQ
4.2.9, 4.3.8, and 4.4.2, a shared offline benchmark, and separate three-node
quorum failover evidence. The 4.3.8 capture pin and replay seed are historical.
The disposable live suite uses 4.3.9.
Load the standalone definitions, queues, and exchanges directly from the
same profile folder. The benchmark and tests also use the stored manifest
to verify and replay each capture. The same directory's
[replay fixtures](integration/topology_profiles/replay) supply fixed API
responses for focused regressions and the small definitions export that seeds
the profile generator. General audit examples use the `complex-topology` profile.
Profile replay and benchmarking run without Docker. Generation is opt-in and
uses a fresh output directory for review before promotion.

Other captures are grouped by the evidence they supply.

| Directory | Evidence |
| --- | --- |
| [`shovel-api`](integration/shovel-api) | Raw 4.2 Management API response fixtures |
| [`shovel-direction`](integration/shovel-direction) | Captured directional shovel and binding evidence |
| [`quorum-configuration`](integration/quorum-configuration) | Focused queue, regular-policy, and operator-policy read-back |

Exchange routing coverage is tested in `unit/test_exchange_routing.py`,
`integration/test_exchange_routing_captures.py`, and
`live/test_exchange_routing_coverage.py`. The existing DLX selector tests cover
the shared traversal, while the new tests focus on publication contexts,
degree-only compatibility, exchange-chain dead ends, and conditional alternates.
The process-transfer test carries both exchange and DLX results.

Effective DLX coverage has focused tests in `unit/test_dead_letter.py`,
`integration/test_dead_letter_captures.py`, and
`live/test_dead_letter_coverage.py`. Live cases compare key and header findings
with broker routing, verify argument/policy precedence, exercise alternate
suppression, and deliver rejected messages through configured and default DLXs.
Each case uses disposable vhosts and cleanup; captures are not regenerated.

The [small RabbitMQ 4.3 import seed](integration/topology_profiles/replay/4.3.8/README.md)
contains a full definitions export and the corresponding queue and exchange
observations. The generator and live import tests use those declarations.
Replay tests use the observations to check the seed's policy selections and
quorum membership against its live test expectations.

Fanout capacity coverage lives in `unit/test_fanout.py`, the result-model and
facade tests, and `integration/test_fanout_captures.py`. It distinguishes
durable, non-durable, and unknown targets; partial membership; dangling queue
types; and complete zero-member sums for known non-quorum targets. The shared
live demo checks durability and capacity metrics from real exports and queue
membership observations. Counts deduplicate parallel bindings and include
only direct queue targets.

The offline capture tests and live import tests share the expectations in
`shared/complex_topology.py`. They assert directed paths with multiplicity,
SCC membership, healthy routes, policy precedence, degree findings, shovel
advisories, effective DLX routing, contextual exchange coverage, the complete
fanout exchange-to-queue map and capacity counts, and queue type counts with
per-vhost defaults. Cycle caps cover
unlimited, partial, exact, and larger-than-result bounds. Reordered capture
copies in pytest's temporary directory verify deterministic graphs and reports.

Queue inventory also has focused coverage in `unit/test_queue_inventory.py`
and `integration/test_queue_inventory_captures.py`. The live test in
`live/test_queue_inventory.py` changes a populated vhost's default and checks
that its existing queue types remain distinct from that default, while an
empty vhost stays in the inventory. These tests do not rewrite captures.

The live fixture imports only resource sections into uniquely named vhosts.
It supplies the configured credentials to shovels in memory, reads fresh queue
and exchange observations, and cleans up the imported resources. It does not
replace broker users or cluster parameters. The intentional loop scenarios
remain empty; routing checks use healthy paths and bounded poison-message
handling.
