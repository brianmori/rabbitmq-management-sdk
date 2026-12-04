# Policy inventory and selection findings

`ClusterAuditor.policy_lookup()` answers which captured queues or exchanges
the broker reported as selecting a regular or operator policy. It works
offline with RabbitMQ 4.2 and 4.3 captures. `policy_inventory()` and
`audit().policy_inventory` expose the same declarations and the selection
evidence for individual resources.
`catch_all_policy_scopes()`, `potential_policy_priority_ties()`, and
`policy_shadowing()` use that inventory and are also available as fields of
`audit()`.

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
and a missing observation or unusable field yields `not_captured`. Standard
exchange information in 4.2 and 4.3 omits the operator policy field.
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
trusted graph transfer. The inventory retains declaration headers and
selection facts. Effective policy settings belong to the separate
[quorum audit](quorum-queue-auditing.md) and [queue limits audit](queue-limits.md).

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

root = Path("tests/integration/rmq-4.2")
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

## Review policy shadowing

A priority-20 policy for `quorum_queues` can take precedence over a priority-10
policy for `queues` with the same pattern. The lower-priority declaration can
still apply to classic queues and streams. `policy_shadowing()` compares readable
declarations with identical pattern text in the same cluster, vhost, and policy
kind. It works from definitions alone, including when the capture has no matching
resources. [RabbitMQ policy priorities](https://www.rabbitmq.com/docs/4.2/policies#policy-priorities).

Each `PolicyShadowing` row contains the lower-priority `declaration` and every
overlapping `higher_priority_policies` declaration. `covered_resource_types`
combines their overlap with the lower-priority scope. `remaining_resource_types`
lists the types left in that scope by this comparison. The supported types are
`classic`, `exchange`, `quorum`, and `stream`. `fully_shadowed` is true when the
combined coverage leaves no supported type in the lower-priority scope. For
example, `queues` and `exchanges` can together cover an `all` declaration. Use
`policy_lookup()` for actual broker-reported selections.

Run this example with the SDK installed. It uses captured declaration headers
and needs no queue or exchange observations.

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
