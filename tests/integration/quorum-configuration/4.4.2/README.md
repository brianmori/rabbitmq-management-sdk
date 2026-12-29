# Focused RabbitMQ 4.4.2 capture evidence

These fixtures were captured on 2026-12-19 with Python 3.12.13 and the
disposable single-node [4.4.2 Compose broker](../../../../docker-compose.rabbitmq-44.yaml).
The Management API reported `rabbitmq_version: 4.4.2` in `/api/overview`.
The `rabbitmq:4.4.2-management` image index digest was
`sha256:55a4d0c7057da93a9888eaba861745a673c863b6fd161e2bb01f0de4802c1df5`.
The run used the Linux arm64 image manifest
`sha256:8851140abbd9198a715aa9915c2e186a5106b7f72676f1981062b663a2ed4c78`.

The [enabled plugins file](../../../../rabbitmq-plugins) explicitly enables
`rabbitmq_management`, `rabbitmq_prometheus`, `rabbitmq_shovel`,
`rabbitmq_shovel_management`, `rabbitmq_federation`, and
`rabbitmq_federation_management`. The broker used
[the shared test configuration](../../../live/rabbitmq.conf).
A native broker query confirmed that `amqp_address_v1` was permitted.

## What the fixtures record

| Fixture | Scope and evidence |
| --- | --- |
| [configuration.json](configuration.json) | Quorum argument and regular-policy read-back, a cluster definitions projection, and matching queue and exchange observations from one vhost. |
| [operator-configuration.json](operator-configuration.json) | The selected regular and operator policies and the broker's effective policy definition in one vhost. The auditor resolves retry to `returned`, minimum 1,000 ms, maximum 8,000 ms, and delivery limit 25. The live broker also reports those retry bounds. |
| [placement-tags.json](placement-tags.json) | The declared quorum argument, both selected policies, the effective policy tag key, and one observed quorum member. |
| [Queue limits and retention](../../queue-limits/rmq-4.4.2.json) | The queue, exchange, binding, policy, and runtime parameter definitions and paired observations for the scenario vhost. Live probes verify classic overflow and the broker's quorum and stream configuration. |
| [Declarations and bindings](../../declaration-compatibility/rmq-4.4.2.json) | Definitions and observations scoped to one vhost. A native AMQP probe verified an active exclusive queue and binding while the connection was open. The broker exported neither and rejected the non-exclusive, non-durable declaration under its default restriction. |
| [Directional shovels](../../shovel-direction/4.4.2.json) | Twenty-one projected dynamic parameters with binding keys, observed delivery or source-address rejection, and the observed legacy-address setting. |

These are scoped projections of separate experiments. The tests read
`/api/definitions` and queue and exchange observations after provisioning.
The quorum projections also include `/api/queues/{vhost}/configured` and
`/api/policies/{vhost}/retry` read-back. Vhost, node, and membership identities
are normalized consistently. The hooks retain selected policy names, exact
argument keys and their presence, and captured nulls in the retained fields.
They exclude accounts, password hashes, unrelated runtime parameters, and
statistics outside each experiment. The shovel projection replaces URI
userinfo and runtime connection details with sanitized URI forms that
retain the transport and vhost evidence used by the test.

## Member placement tag replay

The placement scenario was recorded on the same pinned Linux arm64 image
with Python 3.12.13 on 2026-12-19 at 20:01:59 UTC. The test created one quorum
queue, `configured`, in a disposable vhost. Its declaration supplies `az`.
A regular `all` policy supplies `region`, and an operator `queues` policy
supplies `rack`. The broker reported both selected policies and `rack` in
`effective_policy_definition`.

The SDK collected a sanitized bundle using `GET /api/definitions` and the
complete queue and exchange listings with `page_size=100`. The projection
keeps the queue argument, declarations, and paired observations for one
vhost. The default cluster queue listing omitted the selected and effective
policy fields. The projection uses those three fields from the matching queue
in `GET /api/queues/{vhost}?page=1&page_size=100&disable_stats=true`, read
during the same quiet test window. It retains literal wire keys and removes
accounts, password hashes, grants, and unrelated cluster metadata. The vhost
and node are consistently renamed to `captured` and `rabbit@captured-node`.
The replay records configuration and membership on one node. Node-tag values
and multi-node replica distribution were outside this experiment.

The current hook uses [supplemental policy collection](../../../../docs/capture-contract.md#supplement-missing-queue-policies)
and projects the saved queue directly. The [collector regression](../../test_audit_capture.py)
also replays this example with the three policy fields omitted from the
cluster response and supplied by the vhost listing.

To regenerate this projection, run the placement test in isolation against
the disposable 4.4.2 broker. The hook writes a new file in the scratch directory.

```bash
rabbitmq_placement_evidence=$(mktemp -d)
COMPOSE_PROJECT_NAME="rabbitmq-placement-$(date +%s)-$$" \
  UV_PYTHON=3.12 RABBIT_PLACEMENT_TAG_EVIDENCE_DIR="$rabbitmq_placement_evidence" \
  PYTEST_ADDOPTS="-ra -k test_member_placement_tag_policy_and_capture_round_trip tests/live/test_member_placement_tags.py" \
  just test-live-rmq44
```

The [offline replay test](../../test_quorum_configuration_captures.py)
validates the checked-in projection and confirms the captured selections.

## Repeat the capture

Run from the repository root using a fresh scratch directory. All four
hooks are opt-in and write projections under that directory.

```bash
rabbitmq_evidence=$(mktemp -d)
UV_PYTHON=3.12 \
  RABBIT_QUORUM_CONFIG_EVIDENCE_DIR="$rabbitmq_evidence/quorum" \
  RABBIT_QUEUE_LIMITS_EVIDENCE_DIR="$rabbitmq_evidence/limits" \
  RABBIT_DECLARATION_EVIDENCE_DIR="$rabbitmq_evidence/declarations" \
  RABBIT_SHOVEL_EVIDENCE_DIR="$rabbitmq_evidence/shovels" \
  PYTEST_ADDOPTS="-ra tests/live/test_shovel_routing.py tests/live/test_quorum_configuration.py tests/live/test_queue_limits.py tests/live/test_declaration_compatibility.py tests/live/test_export.py" \
  just test-live-rmq44
```

Verify the legacy-address setting in another shell while the test broker is up.

```bash
docker exec rabbitmq-test-44 rabbitmqctl -q eval \
  'rabbit_deprecated_features:is_permitted(amqp_address_v1).'
```

Check that the observed version is consistent across the projections.
For the shovel replay file, sort the per-case JSON files under
`shovels/4.4.2/` by `parameter.name` and verify the names are unique.
In each case, copy `parameter.name` to `name`, `parameter.value` to `value`,
and retain `observations`. Put those rows in the `cases` array alongside
`broker_version` and the observed `legacy_address_v1_permitted` boolean.
Review the sanitized projections before replacing fixture files, and clean
up the scratch directory afterward.

Use the checked-in files for offline replay.

```bash
UV_PYTHON=3.12 uv run pytest -q \
  tests/integration/test_quorum_configuration_captures.py \
  tests/integration/test_queue_limits_captures.py \
  tests/integration/test_declaration_compatibility_captures.py \
  tests/integration/test_shovel_direction_captures.py
```
