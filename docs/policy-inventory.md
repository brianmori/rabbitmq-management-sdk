# Policy inventory and selection findings

`ClusterAuditor.policy_lookup()` answers which captured queues or exchanges
the broker reported as selecting a regular or operator policy. It works
offline with RabbitMQ 4.2, 4.3, and 4.4 captures. `policy_inventory()` and
`audit().policy_inventory` expose the same declarations and the selection
evidence for individual resources.
`catch_all_policy_scopes()`, `potential_policy_priority_ties()`,
`policy_priority_tie_consequences()`, `policy_shadowing()`, and
`policy_exchange_references()` use that inventory and are also available as
fields of `audit()`.

## Look up a declared policy

Run this example with the SDK installed. It uses in-memory definitions and
observations. For saved files, use
`ClusterAuditor.from_files(definitions_path, queues_path=queues_path, exchanges_path=exchanges_path)`.

```python
from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ClusterDefinitionsResponse,
)
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse
from rabbitmq_management_sdk.topology import PolicyId, PolicyKind

vhost = "/payments"
definitions = ClusterDefinitionsResponse.model_validate({
    "rabbitmq_version": "4.3.6",
    "vhosts": [{"name": vhost, "metadata": {"default_queue_type": "classic"}}],
    "queues": [
        {"name": name, "vhost": vhost, "durable": True, "auto_delete": False}
        for name in ("a", "b", "c")
    ],
    "policies": [{
        "name": "retention",
        "vhost": vhost,
        "pattern": ".*",
        "apply-to": "queues",
        "priority": 10,
        "definition": {"message-ttl": 60000},
    }],
})
observations = [
    QueueResponse.model_validate({
        "name": name,
        "vhost": vhost,
        "type": "classic",
        "durable": True,
        "auto_delete": False,
        "arguments": {"x-queue-type": "classic"},
        "node": "rabbit@captured",
        "state": "running",
        **fields,
    })
    for name, fields in (
        ("a", {"policy": "retention"}),
        ("b", {"policy": None}),
        ("c", {}),
    )
]
auditor = ClusterAuditor(definitions, queues=observations, exchanges=[])
key = PolicyId(vhost, "retention", PolicyKind.REGULAR, auditor.topology.cluster_id)
match = auditor.policy_lookup(key)
assert match is not None
print("Selected resources", [resource.name for resource in match.selected_resources])
for selection in auditor.policy_inventory().selections:
    if selection.resource.vhost == vhost and selection.kind is key.kind:
        print(selection.resource.name, selection.status)
```

```text
Selected resources ['a']
a selected
b no_selection
c not_captured
```

`PolicyId` uses the captured cluster ID, exact vhost, kind and name. A
regular and operator policy can share a name, and one resource can select
both. Older captures can have `cluster_id=None`. Use the ID from the
audited topology rather than its display label. The lookup returns `None`
when the key has no unique readable declaration.

## Interpret the inventory

`PolicyCoverage.declaration` retains the policy's pattern, `apply_to` and
priority. Regular declarations come from `policies`. Operator declarations
come from the runtime parameters with `component="operator_policy"`. Each
`selected_resources` tuple is ordered by complete resource identity. It
links named observations to a uniquely captured declaration with a compatible
`apply_to` scope. If the declaration is missing, ambiguous, unreadable, or
outside that scope, the reported name can still be available in the resource
selection row. Existing routing and queue configuration validation continues
to apply when the topology is constructed.
[RabbitMQ policy guide](https://www.rabbitmq.com/docs/4.2/policies),
[4.2.9 broker policy declarations](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_policy.erl#L49-L63).

`PolicyInventory.selections` contains one row per resource and policy kind,
ordered by resource identity with regular before operator. It includes
queues and exchanges contained in the graph and resources found only in the
observations. `missing_selections` returns the subset with unavailable
evidence. Purely dangling identities have no selection rows. A nonempty
captured name yields `selected`, explicit JSON null yields `no_selection`,
and a missing observation or empty policy name yields `not_captured`. Standard
exchange information in 4.2, 4.3, and 4.4 omits the operator policy field.
[4.2.9 exchange information](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_exchange.erl#L30-L34),
[4.3.6 exchange information](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.6/deps/rabbit/src/rabbit_exchange.erl#L30-L34).

An empty `selected_resources` tuple means the capture established no
selection for that declaration. It is insufficient to conclude a policy is
unused. The inventory relies on the named selection field alone. Patterns,
priorities and effective settings carry no evidence of which name RabbitMQ
selected. Supply complete paired resource observations from the same broker
and capture window. Preserve field presence when saving them.
[Capture contract](capture-contract.md).

`ClusterAuditor.from_topology()` works with the retained evidence after
trusted graph transfer. The inventory retains declaration headers, supported
settings for tie comparisons, exchange references, and selection facts. The
[quorum audit](quorum-queue-auditing.md) and [queue limits audit](queue-limits.md)
report effective settings.

For quorum member placement on RabbitMQ 4.4, the selected regular and
operator policies can each declare `member-placement-tag`. Read the captured
values from the exported regular policy and operator runtime parameter, and
the merged value from the queue's `effective_policy_definition` when the
broker includes it. Use the queue's reported policy names for selection.
A tag key in an effective definition
cannot identify the selected policy by itself.
[Quorum member placement configuration](quorum-queue-configuration.md#choose-a-member-placement-tag-key)

## Review observed coverage of a catch-all policy

`catch_all_policy_scopes()` recognizes the exact pattern text `.*`. Each
`CatchAllPolicyScope` contains a `declaration` with its identity, kind, vhost,
`apply_to` scope, and priority. Its `selected_resources` come from broker-reported
names. `missing_selections` contains `not_captured` rows in the same vhost and
policy kind for resources within the declaration's `apply_to` scope. An explicit
null remains `no_selection` in the inventory. A policy with zero observed
selections can still be in use.

Continue the in-memory example above with the same `auditor`.

```python
(scope,) = auditor.catch_all_policy_scopes()
print("Observed selections", [resource.name for resource in scope.selected_resources])
print("Unavailable", [row.resource.name for row in scope.missing_selections])
```

```text
Observed selections ['a']
Unavailable ['c']
```

## Review potential priority ties

`potential_policy_priority_ties()` returns each unordered pair as a
`PotentialPolicyPriorityTie` with `first` and `second` declarations. The policies
must share a cluster, vhost, policy kind, exact pattern text, and priority. Their
`apply_to` scopes must overlap. For example, `all` overlaps `queues`, and
`queues` overlaps `quorum_queues`. The `queues` and `exchanges` scopes are disjoint.
The audit preserves broker-reported fractional priorities, so `1.5` ties with
`1.5` and ranks below `1.6`.
Repeated identical headers contribute once. A conflicting set of headers for one
policy identity leaves its declaration ambiguous.

The comparison uses literal pattern equality and can find a pair with zero
matching resources in the capture. Any actual selection still comes from the
broker's named observation. The findings return immutable tuples in canonical
order and leave operational severity to the caller.

Run this example from the repository root with the SDK installed. It replays the
saved RabbitMQ 4.2 capture. The two policies share the pattern `^orders\.q$`,
the `queues` scope, and priority `10` in vhost `policy`.

```python
from pathlib import Path

from rabbitmq_management_sdk import ClusterAuditor

root = Path("tests/integration/topology_profiles/replay/4.2.9")
auditor = ClusterAuditor.from_files(
    root / "full-export-definitions.json",
    queues_path=root / "queues-get-all-no-stats.json",
    exchanges_path=root / "exchanges-get-all-no-stats.json",
    in_cluster_amqp_hosts={"localhost"},
)
tie = next(row for row in auditor.potential_policy_priority_ties() if row.first.pattern == r"^orders\.q$")
for declaration in (tie.first, tie.second):
    coverage = auditor.policy_lookup(declaration.id)
    assert coverage is not None
    print(declaration.id.name, [resource.name for resource in coverage.selected_resources])
```

```text
tie-dlx-a []
tie-dlx-b ['orders.q']
```

## Compare settings in a potential tie

In the capture above, choosing `tie-dlx-a` would supply `dlx.a` as the declared
dead-letter exchange. `tie-dlx-b` supplies `dlx.b` and RabbitMQ reported selecting
it for `orders.q`. Continue the example above with the same `auditor` and `tie`.

```python
result = next(row for row in auditor.policy_priority_tie_consequences() if row.tie == tie)
for difference in result.differences:
    print(difference.key, difference.first_value, difference.second_value, difference.resource_types)
print(tie.first.id.name, [resource.name for resource in result.first_selected_resources])
print(tie.second.id.name, [resource.name for resource in result.second_selected_resources])
```

```text
dead-letter-exchange dlx.a dlx.b ('classic', 'quorum')
tie-dlx-a []
tie-dlx-b ['orders.q']
```

`policy_priority_tie_consequences()` returns one `PolicyPriorityTieConsequence`
per potential tie, including ties with no captured selections or no differences
among the supported settings. Each `PolicySettingDifference` includes the
literal policy key, the values from the first and second declarations, and the
resource types that can use the key and for which both declarations are
eligible. RabbitMQ can exclude an entire policy from a queue type when its
definition contains an unsupported key. For example, adding `message-ttl` to a policy with
`max-length-bytes` excludes streams from the byte-limit difference, even with
an `apply_to` scope of `all`. The audit uses the queue policy exclusions shared
by RabbitMQ 4.2, 4.3, and 4.4 and compares the settings below.
[RabbitMQ 4.2.9 applicability check](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_queue_type.erl#L426-L432),
[4.2.9 stream policy exclusions](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_stream_queue.erl#L1412-L1423),
[4.3.8 stream policy exclusions](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_stream_queue.erl#L1418-L1432),
[4.4.2 regular and operator policy matching](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_policy.erl#L148-L199).

The [queue type exclusions](../src/rabbitmq_management_sdk/topology/_policy_eligibility.py)
also apply when [resolving routes](topology-graph-construction.md#policy-selection-and-incomplete-captures)
and [queue settings](queue-limits.md#read-capture-evidence) without broker selections.

| Resource types | Policy keys |
| --- | --- |
| Exchanges | `alternate-exchange` |
| Classic and quorum queues | `dead-letter-exchange`, `dead-letter-routing-key`, `expires`, `max-length`, `message-ttl`, `overflow` |
| Quorum queues | `dead-letter-strategy`, `delivery-limit` |
| Classic, quorum, and stream queues | `max-length-bytes` |
| Streams | `max-age` |

`None` in a difference means the key was omitted from that declaration. An
explicit null, opaque captured value, or conflicting values across duplicate
declarations put the affected key in `unavailable_keys`. If a definition is
unavailable, every supported key in the shared scope is unavailable. A
credential-like exchange name can be compared when captured resource evidence
confirms the exact name in the same vhost. Redaction placeholders remain
unavailable. The audit compares declared scalars literally, so two duration
strings can differ even if they represent the same duration. Known integer
fields require JSON integers. Custom and plugin settings are outside this
comparison.

The selection tuples contain resources in the shared `apply_to` scope whose
observations name either declaration in its own policy kind. This preserves
the reported name even if a setting difference excludes that resource type.
The capture can report selections without establishing the effective setting
because queue arguments, other policies, and broker defaults can also supply
values. The caller decides how to act on each difference.
[RabbitMQ policy priorities](https://www.rabbitmq.com/docs/4.2/policies#policy-priorities),
[queue limits and retention](queue-limits.md), and the
[quorum audit](quorum-queue-auditing.md).

## Review policy shadowing

A priority-20 policy for `quorum_queues` can take precedence over a priority-10
policy for `queues` with the same pattern. The lower-priority declaration can
still apply to classic queues and streams. `policy_shadowing()` compares readable
declarations with identical pattern text in the same cluster, vhost, and policy
kind. It works from definitions alone, including when the capture has no matching
resources. [RabbitMQ policy priorities](https://www.rabbitmq.com/docs/4.2/policies#policy-priorities).

The audit narrows each policy's `apply_to` scope using captured definition keys
and the [same queue-type exclusions used for priority ties](#compare-settings-in-a-potential-tie).
For example, on RabbitMQ 4.2.9 and 4.3.8, a priority-2 `queues` policy with
`message-ttl` contributes no stream coverage. A priority-1 `streams` policy
with `max-length-bytes` and the same `^review` pattern can still be selected
for `review-stream`. If the higher-priority policy instead sets `max-length-bytes`,
it can cover streams and fully shadow the lower-priority policy.

Each `PolicyShadowing` row contains the lower-priority `declaration` and every
higher-priority declaration that shares an eligible resource type, in
`higher_priority_policies`. `covered_resource_types` combines those overlaps.
`remaining_resource_types` lists the lower-priority declaration's eligible types
left uncovered. The supported types are `classic`, `exchange`, `quorum`, and
`stream`. `fully_shadowed` is true when the combined coverage leaves no eligible
type uncovered. For example, eligible `queues` and `exchanges` policies can
together cover an `all` declaration. A declaration with no eligible overlap
produces no row. Use `policy_lookup()` for actual broker-reported selections.

Run this example with the SDK installed. It uses policy declarations and needs
no queue or exchange observations.

```python
from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ClusterDefinitionsResponse,
)

definitions = ClusterDefinitionsResponse.model_validate({
    "vhosts": [{"name": "/orders"}],
    "policies": [
        {
            "name": name,
            "vhost": "/orders",
            "pattern": r"^orders\.",
            "apply-to": scope,
            "priority": priority,
            "definition": {"max-length-bytes": 100000},
        }
        for name, scope, priority in (
            ("baseline", "queues", 10),
            ("quorum-first", "quorum_queues", 20),
        )
    ],
})
(finding,) = ClusterAuditor(definitions).policy_shadowing()
print(finding.declaration.id.name, finding.fully_shadowed)
print("Covered", finding.covered_resource_types)
print("Remaining", finding.remaining_resource_types)
```

```text
baseline False
Covered ('quorum',)
Remaining ('classic', 'stream')
```

## Check exchanges named by a policy

A policy can name a deleted dead-letter or alternate exchange before any
resource selects it. `policy_exchange_references()` returns a
`PolicyExchangeReference` for each named target captured in a readable policy
declaration. The row contains the `policy` identity, the `kind` (`dead-letter-exchange`
or `alternate-exchange`), the `target` exchange identity in the same vhost, and
its `status`. The evaluation uses exact name strings, including the empty string
for the default exchange. A null setting supplies no named target.

| Status | Evidence |
| --- | --- |
| `present` | The target has a captured declaration or observation, or is a [standard predeclared exchange](topology-graph-construction.md#supplementing-exchanges-omitted-by-definitions) in a declared vhost. |
| `missing` | The target is absent from a complete exchange listing and the capture supplies no positive presence evidence. |
| `undetermined` | The target is a redaction placeholder, or the capture supplies no positive presence evidence and the exchange listing is omitted or filtered. |

Redaction placeholders such as `[redacted]` and `[redacted 1]` stay
`undetermined` even when the listing is complete or an exchange has the same
literal name.

RabbitMQ can omit internal exchanges from definitions exports, and exchange
listings can supply their names even when the routing graph has no node for
them. Supply the complete queue and exchange observation pair to establish a
missing target. Saved capture replay uses the exchange page counts to recognize
filtering. The capture still depends on account visibility and acquisition scope.
[RabbitMQ 4.2.9 export rules](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_definitions.erl#L996-L1009),
[RabbitMQ 4.3.8 export rules](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_definitions.erl#L1023-L1036),
[capture contract](capture-contract.md#collect-compatible-inputs).

Run this example with the SDK installed. The synthetic snapshots contain a
`future-parking` policy with zero queue selections. The second supplies an
empty exchange observation array to illustrate a listing with no `orders.dlx`.

```python
from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse

definitions = ClusterDefinitionsResponse.model_validate({
    "vhosts": [{"name": "/orders"}],
    "exchanges": [],
    "policies": [{
        "name": "future-parking",
        "vhost": "/orders",
        "pattern": r"^orders\.",
        "apply-to": "queues",
        "priority": 10,
        "definition": {"dead-letter-exchange": "orders.dlx"},
    }],
})

for auditor in (ClusterAuditor(definitions), ClusterAuditor(definitions, queues=[], exchanges=[])):
    (reference,) = auditor.policy_exchange_references()
    print(reference.policy.name, reference.target.name, reference.status)
```

```text
future-parking orders.dlx undetermined
future-parking orders.dlx missing
```

The inventory retains these immutable rows in canonical order for trusted
graph transfer with `from_topology()`. Use [dead-letter coverage](dead-letter-coverage.md)
or [exchange routing coverage](exchange-routing-coverage.md) to inspect effective
routes on resources with known selections.

## Check caller-defined policy contracts

A deployment can require `orders` to select its operator policy and have an
effective byte limit of at most 2 KiB. A `PolicyContract` names one queue and
contains a nonempty tuple of conditions. Use the full queue identity, including
the auditor's cluster ID. Expected policy and exchange identities must share
the queue's cluster and vhost.

| Constructor | Requirement |
| --- | --- |
| `PolicyCondition.selects_policy(policy_id)` | RabbitMQ reported the exact selected policy for the requested regular or operator kind. |
| `PolicyCondition.byte_limit_at_most(limit)` | The effective byte limit is configured and at or below the supplied nonnegative integer. Streams use their effective byte retention limit. |
| `PolicyCondition.dead_letter_exchange_is(exchange_id)` | The configured dead-letter exchange has the specified identity. Use `""` as the default exchange name. |

For delivery limits, retry, timeouts and dead lettering on quorum queues,
see [quorum delivery policy contracts](#check-quorum-delivery-policy-contracts).

The byte and exchange predicates use the queue's resolved configuration.
[Queue limits](queue-limits.md) explains the precedence of policy and
declaration inputs. A matching configured name satisfies the dead-letter
condition even when the exchange is missing from the capture. Conflicting
routing keys on edges to the same exchange leave that identity known. Edges to
distinct target exchanges leave the condition undetermined. The coverage report
shows routing conflicts and exchange presence. [Dead-letter coverage](dead-letter-coverage.md).

Run this example from the repository root with the SDK installed. It uses a
saved RabbitMQ 4.3.8 capture with an operator cap of 2,048 bytes on `orders`.

```python
import json
from pathlib import Path

from rabbitmq_management_sdk import ClusterAuditor, ExchangeResponse, QueueResponse
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import NodeId, NodeKind, PolicyCondition, PolicyContract, PolicyId, PolicyKind

capture = json.loads(Path("tests/integration/queue-limits/rmq-4.3.8.json").read_text())
auditor = ClusterAuditor(
    ClusterDefinitionsResponse.model_validate(capture["definitions"]),
    queues=[QueueResponse.model_validate(row) for row in capture["queues"]],
    exchanges=[ExchangeResponse.model_validate(row) for row in capture["exchanges"]],
)
vhost = "captured"
cluster_id = auditor.cluster_id
orders = NodeId(vhost, "orders", NodeKind.QUEUE, cluster_id)
work = NodeId(vhost, "work", NodeKind.QUEUE, cluster_id)
budget = PolicyId(vhost, "orders-operator-policies", PolicyKind.OPERATOR, cluster_id)
parking = NodeId(vhost, "errors", NodeKind.EXCHANGE, cluster_id)
contracts = (
    PolicyContract("Order guardrails", orders, (
        PolicyCondition.selects_policy(budget),
        PolicyCondition.byte_limit_at_most(2_048),
    )),
    PolicyContract("Smaller order budget", orders, (PolicyCondition.byte_limit_at_most(1_024),)),
    PolicyContract("Work parking", work, (PolicyCondition.dead_letter_exchange_is(parking),)),
)
for result in auditor.evaluate_policy_contracts(contracts):
    print(result.contract.name, result.verdict)
```

```text
Order guardrails satisfied
Smaller order budget violated
Work parking satisfied
```

Each immutable `PolicyContractResult` includes one `PolicyConditionResult`
per condition in the supplied order. The contract is `violated` if any
condition is violated, `undetermined` if evidence leaves any condition
undetermined and none are violated, and `satisfied` if every condition is
satisfied. Callers decide how CI handles each verdict.

A policy mismatch or an explicit null selector violates a named-selection
requirement. An omitted selector leaves it undetermined. An observation-only
queue can establish its selection, while effective conditions require a queue
node with the applicable configuration evidence. An unset or inapplicable
setting violates a required value. Unknown and opaque setting values remain
undetermined. So do conflicting dead-letter exchange values and negative byte
limits in hand-built graphs. For a queue with no DLX edge or retained DLX
evidence, queue-limits metadata alone leaves the DLX condition undetermined.
A declared or observed exchange identity can
establish a literal DLX name that resembles a URI. Redaction placeholders leave
the condition undetermined. Each condition exposes its `PolicySelection` or
`ConfigurationValue` evidence when available.

Use `auditor.audit(policy_contracts=contracts).policy_contracts` for the same
results in the aggregate audit. Batches retain caller order and can be evaluated
after file replay or trusted `from_topology()` transfer.

Pass the same batch as `policy_contracts` when comparing captures to inspect
each contract's before and after verdicts along with each condition's evidence.
[Offline comparison example](capture-comparison.md#compare-policy-contract-outcomes)

## Check quorum delivery policy contracts

A queue can keep selecting the same policy while its delivery limit changes
from 5 to unlimited. Combine `selects_policy(...)` with
`delivery_limit_at_most(5)` to catch that change. The selection still
satisfies its condition, but the unlimited value violates the contract.

These four conditions read the queue's [resolved quorum settings](quorum-queue-auditing.md#values-and-evidence).

| Constructor | Requirement |
| --- | --- |
| `PolicyCondition.delivery_limit_at_most(limit)` | The effective delivery limit is finite and at most `limit`. Any negative captured value means unlimited. |
| `PolicyCondition.delayed_retry_type_is(retry_type)` | The effective retry selector equals `disabled`, `all`, `failed`, or `returned`. A requested selector can resolve to `disabled` without a positive retry minimum. |
| `PolicyCondition.consumer_timeout_at_most(timeout_ms)` | The queue's acknowledgement timeout in milliseconds is at most `timeout_ms`. The disconnected-consumer timeout is a separate setting. |
| `PolicyCondition.dead_letter_strategy_is(strategy)` | The effective strategy equals `disabled`, `at-most-once`, or `at-least-once`. Dead lettering is disabled when no dead-letter exchange is configured. Incompatible overflow can reduce `at-least-once` to `at-most-once`. |

Both ceilings accept nonnegative integers, including zero. Invalid choices,
negative ceilings and booleans raise `TopologyValidationError`.

Run this example from the repository root with the SDK installed. The
[RabbitMQ 4.4.2 capture](../tests/integration/quorum-configuration/4.4.2/README.md#what-the-fixtures-record)
shows an operator policy setting the effective delivery limit to 25. The
contract allows at most 20.

```python
import json
from pathlib import Path

from rabbitmq_management_sdk import ClusterAuditor, ExchangeResponse, QueueResponse
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import ConfigurationValue, NodeId, NodeKind, PolicyCondition, PolicyContract

path = Path("tests/integration/quorum-configuration/4.4.2/operator-configuration.json")
capture = json.loads(path.read_text(encoding="utf-8"))
auditor = ClusterAuditor(
    ClusterDefinitionsResponse.model_validate(capture["definitions"]),
    queues=[QueueResponse.model_validate(row) for row in capture["queues"]],
    exchanges=[ExchangeResponse.model_validate(row) for row in capture["exchanges"]],
)
queue = NodeId("captured", "configured", NodeKind.QUEUE, auditor.cluster_id)
contract = PolicyContract(
    "Worker delivery",
    queue,
    (
        PolicyCondition.delivery_limit_at_most(20),
        PolicyCondition.delayed_retry_type_is("returned"),
        PolicyCondition.consumer_timeout_at_most(120_000),
        PolicyCondition.dead_letter_strategy_is("disabled"),
    ),
)
(result,) = auditor.evaluate_policy_contracts([contract])
for row in result.conditions:
    if isinstance(row.evidence, ConfigurationValue):
        print(row.condition.kind, row.evidence.value, row.verdict)
print(result.contract.name, result.verdict)
```

```text
delivery_limit_at_most 25 violated
delayed_retry_type_is returned satisfied
consumer_timeout_at_most 120000 satisfied
dead_letter_strategy_is disabled satisfied
Worker delivery violated
```

The conditions require a quorum queue. Classic queues and streams yield
`not_applicable` evidence and a violation. On 4.2, delayed retry and the
queue-owned timeout are also inapplicable, even when the capture contains a
[legacy channel timeout](quorum-queue-configuration.md#related-43-behavior-changes).
An unknown setting leaves the condition `undetermined`, including when a
global timeout default was omitted or selected and effective policies
disagree. Inspect the setting's `evidence` and `uncertainties` for the cause.
The verdict describes captured configuration. Use [dead-letter coverage](dead-letter-coverage.md)
to check whether a configured exchange can route a message.
