# Disposable declaration and binding captures

The queue declaration fixtures came from the repository's disposable Compose brokers
running RabbitMQ 4.2.9 and 4.3.8 in November 2026. The 4.4.2 fixture was captured
on 2026-12-19. Each file contains definitions and
paired Management API observations projected to one test vhost. The capture
renames the vhost and queue observation node, selects the wire fields used by
the replay, and drops cluster identifiers, users and all other vhosts. The
`observations` section holds results of the native AMQP declaration probe
while the exclusive queue's connection was open.

All three brokers accepted the exclusive non-durable classic declaration and
omitted it from the broker's queue definitions while it existed. The
non-exclusive declaration succeeded on 4.2.9 and failed on the default
4.3.8 and 4.4.2 setups with the `transient_nonexcl_queues` restriction. The captured
bindings were created and exported during the run. They provide no evidence
about restart behavior.

The 4.4.2 fixture also records the native check for the explicit binding to
the exclusive queue. The binding existed while the connection was open, and
the broker excluded it from the export. See the
[4.4.2 capture provenance](../quorum-configuration/4.4.2/README.md).

Regenerate in a temporary directory and review the projected JSON before
copying fixtures into the repository.

```sh
rabbitmq_evidence=$(mktemp -d)
UV_PYTHON=3.12 \
  PYTEST_ADDOPTS=tests/live/test_declaration_compatibility.py \
  RABBIT_DECLARATION_EVIDENCE_DIR="$rabbitmq_evidence" \
  just test-live-rmq44
```

Captured broker versions determine the output filenames.

## Topic binding wildcard limit replay

[`rmq-4.2.9-topic-bindings.json`](rmq-4.2.9-topic-bindings.json) was captured
on 2026-12-19 at 20:43 UTC using Python 3.12.13 and the disposable Linux arm64
[RabbitMQ 4.2.9 Compose broker](../../../docker-compose.rabbitmq-42.yaml).
The `rabbitmq:4.2.9-management` image index digest was
`sha256:a3afd4d8dcae7d2baccc92500da74516057ed3babb7d37cf405715bb7c798660`.

The live test created topic and direct sources and used each to bind one
queue and one exchange with `a.#.b.#` and `a.#.b.#.#`. It confirmed all eight
bindings in the source-to-destination listings and `GET /api/definitions`.
The fixture projects that export to the scenario's exchanges, queue, and
bindings, sorts the rows, and renames the vhost to `captured`. It retains
the broker version, literal keys, and argument maps. This projection contains
only the scenario vhost's declarations and omits cluster identifiers and
account data. It establishes declaration acceptance on 4.2.9.

The same test checks that 4.3.9 and 4.4.2 refuse the three-wildcard topic
binding for each destination and verifies absence in both the binding
listings and definitions. The direct exchanges accept both keys. The
[offline replay test](../test_declaration_compatibility_captures.py) checks the
captured 4.2.9 bindings against each later target.

Regenerate the projection in a fresh scratch directory and review it before
copying it into the repository.

```sh
rabbitmq_topic_evidence=$(mktemp -d)
COMPOSE_PROJECT_NAME="rabbitmq-topic-$(date +%s)-$$" \
  UV_PYTHON=3.12 RABBIT_TOPIC_BINDING_EVIDENCE_DIR="$rabbitmq_topic_evidence" \
  PYTEST_ADDOPTS="-ra -k test_topic_binding_standalone_hash_limit tests/live/test_bindings.py" \
  just test-live-rmq42
```
