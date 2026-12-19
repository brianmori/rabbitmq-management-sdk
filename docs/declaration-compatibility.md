# Binding durability and redeclaration compatibility

Use `ClusterAuditor.binding_durability()` to read the endpoint flags of
captured bindings. Use `ClusterAuditor.queue_declaration_compatibility()`
to check non-durable classic queue declarations against the RabbitMQ 4.3
default. Use `ClusterAuditor.topic_binding_compatibility()` to check the
standalone `#` wildcard limit on a target release. All three work offline,
including through `ClusterAuditor.from_topology()`, and appear in `audit()`.

## Read the findings together

Run this example from the repository root with the SDK installed. The
sanitized RabbitMQ 4.2.9 capture contains a non-durable classic queue called
`shared` and a binding from a durable exchange to that queue.

```python
import json
from pathlib import Path

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse

path = Path("tests/integration/declaration-compatibility/rmq-4.2.9.json")
capture = json.loads(path.read_text(encoding="utf-8"))
auditor = ClusterAuditor(
    ClusterDefinitionsResponse.model_validate(capture["definitions"]),
    queues=[QueueResponse.model_validate(entry) for entry in capture["queues"]],
    exchanges=[ExchangeResponse.model_validate(entry) for entry in capture["exchanges"]],
)

for binding in auditor.binding_durability():
    if (binding.source.name, binding.target.name) == ("source.durable", "shared"):
        print("Binding", binding.source_durable, binding.target_durable, binding.classification)

for queue in auditor.queue_declaration_compatibility():
    print("Queue", queue.queue.name, queue.target_version, queue.assumes_default_settings, queue.status)
```

```text
Binding True False semi_durable
Queue shared 4.3 True rejected_by_default
```

Both rows describe the same captured queue. The binding row describes the
endpoints. The queue row predicts the outcome of submitting that queue
declaration under the specific target default.

## Binding durability

Each `BindingDurability` retains its original `binding` edge, including the
routing key and arguments. Its `source` and `target` are complete `NodeId`
values. Queue and exchange destinations use the same endpoint categories.
Parallel bindings remain separate. The order follows `edge_sort_key`.

| Source durable | Target durable | Classification |
| --- | --- | --- |
| `True` | `True` | `fully_durable` |
| `True` | `False` | `semi_durable` |
| `False` | `False` | `fully_transient` |
| `False` | `True` | `unclassified` |
| Either flag is `None` | | `unknown` |

The categories follow the versioned exchange guides. The guides leave the
transient-source, durable-target combination unnamed, so the SDK returns
both flags with `unclassified`. The 4.2 legacy Mnesia route-table helper
uses a different mapping for mixed endpoint flags. A capture records endpoint
configuration and cannot establish route-table placement or restart behavior.
[RabbitMQ 4.2 exchanges](https://www.rabbitmq.com/docs/4.2/exchanges#binding-durability),
[RabbitMQ 4.3 exchanges](https://blog.rabbitmq.com/docs/4.3/exchanges#binding-durability),
[4.2.9 route-table helper](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_binding.erl#L160-L168).

Only captured binding edges get a row. Dead-letter, alternate and shovel hops,
and the implicit default-exchange routes are outside this finding.

## The RabbitMQ 4.3 default queue declaration rule

Each `QueueDeclarationCompatibility` row represents a declared classic queue
with `durable=False`. Durable queues, quorum queues, streams and other queue
types are outside the result. Rows are sorted by full queue identity.

The target is always RabbitMQ `4.3` with default settings for
`deprecated_features.permit.transient_nonexcl_queues`. The input broker
version describes the capture. A target deployment can explicitly permit
these declarations, and that override may be absent from captured evidence.
[RabbitMQ 4.3.0 release notes](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.0/release-notes/4.3.0.md#deprecated-features-are-now-disabled-by-default).

| Observed `exclusive` | Status under the target default |
| --- | --- |
| `False` | `rejected_by_default` |
| `True` | `not_affected` by this rule |
| `None` | `indeterminate` |

The parser keeps exclusivity from a matching queue observation when its type
and durable flag agree with the declaration. A missing observation or an
omitted or null flag leaves exclusivity unknown. Queue names, `auto_delete`
and definitions alone cannot establish it. Exclusive queues are omitted by
the broker's definitions export, so observation-only queues fall outside this
declared-queue report. The capture can omit temporary queues. [Capture contract](capture-contract.md),
[RabbitMQ 4.3 definitions export](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.6/deps/rabbit/src/rabbit_definitions.erl#L303-L320).

The status addresses a declaration request under one default setting. It
does not assess whether a captured queue is currently operating or whether
any other declaration constraint would apply.

## Check topic binding redeclarations

A topic exchange captured on 4.2.9 can have a binding with key `a.#.b.#.#`.
Recreating it on 4.3.9 or 4.4.2 fails because it has three standalone `#`
words and those releases allow two. The audit splits the key at literal
dots. Adjacent `#` words count individually. An embedded `#` such as `c#`,
an asterisk, and an empty word contribute zero. For example, `a.#.b.#.c#`
counts two. Both queue and exchange destinations use the same rule.
[4.2.9 validator](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_exchange_type_topic.erl#L45-L48),
[4.3.9 validator](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.9/deps/rabbit/src/rabbit_exchange_type_topic.erl#L30-L69),
[4.4.2 validator](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_exchange_type_topic.erl#L30-L69)

The default target is `4.4.2`. Use `topic_binding_compatibility(target_version=...)`
or `audit(topic_binding_target_version=...).topic_binding_compatibility` to
select an exact stable release. The classic-queue check still uses the fixed
4.3 default. `captured_broker_versions` retains the source version evidence.
The target determines the rule independently of that evidence.

| Target releases checked in source | Standalone `#` cap |
| --- | --- |
| 4.2.9 and 4.3.0 through 4.3.4 | No cap from this validator |
| 4.3.5 through 4.3.9 and 4.4.0 through 4.4.2 | Two |

The 4.3 patch boundary is 4.3.5. Other targets, including suffixed versions,
have `target_verified=False`. A `limit` of `None` can indicate an unverified
rule or a verified target without this cap. Check `target_verified` to tell
which applies. The live suite exercises 4.2.9, 4.3.9, and 4.4.2.
[4.3.4 validator](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.4/deps/rabbit/src/rabbit_exchange_type_topic.erl#L49-L50),
[4.3.5 validator](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.5/deps/rabbit/src/rabbit_exchange_type_topic.erl#L30-L69)

`TopicBindingCompatibilityReport.bindings` retains each original edge in
`edge_sort_key` order. Parallel arguments and dangling destinations remain
visible. A confirmed topic source with a known key yields `within_limit` or
`exceeds_limit` for a verified target. A missing or conflicting source type
yields `source_type_unknown`. An unavailable key on a normalized binding gives
`routing_key_not_captured`. An unverified target gives `target_unverified` when
the source and key are known. Use `indeterminate_bindings` to inspect those gaps and
`incompatible_bindings` for confirmed excesses. `bindings_captured` records
whether the definitions supplied the binding section. Direct exchanges can
use the same key text and fall outside the topic check. Routing and cycle
analysis still use the original capture.

Run this example from the repository root with the SDK installed. It replays
accepted 4.2.9 binding declarations against two later targets.

```python
from pathlib import Path

from rabbitmq_management_sdk import ClusterAuditor

path = Path("tests/integration/declaration-compatibility/rmq-4.2.9-topic-bindings.json")
auditor = ClusterAuditor.from_files(path)
for target in ("4.2.9", "4.3.9", "4.4.2"):
    result = auditor.topic_binding_compatibility(target_version=target)
    print(result.captured_broker_versions[0], result.target_version, len(result.incompatible_bindings))
```

```text
4.2.9 4.2.9 0
4.2.9 4.3.9 2
4.2.9 4.4.2 2
```

The two incompatibilities are the same three-wildcard key on the two topic
bindings, one to a queue and one to an exchange. Each result describes the
standalone wildcard rule. Destination existence and other declaration
constraints are separate considerations.
[Topic binding replay provenance](../tests/integration/declaration-compatibility/README.md#topic-binding-wildcard-limit-replay)

## Disposable broker evidence

RabbitMQ 4.2.9, 4.3.8, and 4.4.2 accepted an exclusive non-durable classic
queue and omitted it from definitions while its connection was open. 4.2.9
accepted a non-exclusive non-durable classic declaration. 4.3.8 and 4.4.2 rejected
that declaration under the default rule. All three accepted exchange-to-exchange
bindings for all four endpoint durability combinations, including two
transient exchanges, and bindings from either source durability to a durable
queue. The native probe on 4.4.2 and 4.3.9 found that the export also omitted
the explicit binding to the open exclusive queue. 4.2.9 included that binding.
The public compatibility finding still evaluates the RabbitMQ 4.3 default.
[Sanitized captures and reproduction](../tests/integration/declaration-compatibility/README.md).
