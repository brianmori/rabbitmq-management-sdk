# Compare two captures of one cluster

Suppose the direct exchange `events` in vhost `orders` routes the empty
routing key to `worker`. After a deployment removes that binding, a
comparison can show the exact binding that disappeared and whether the
publication still satisfies your routing contract.

## Compare saved captures and a routing contract

Install the SDK and place two bundles from the same RabbitMQ cluster at
`before.json` and `after.json`. Collect and save each bundle using the
[capture workflow](capture-contract.md#collect-save-and-replay-an-audit-capture).
For this example, the starting capture has an `events` → `worker` binding
with key `""` and arguments `{}`. In the later capture, the exchange and
queue still exist, the binding is absent, and no other route handles the key.

```python
from pathlib import Path

from rabbitmq_management_sdk import AuditCapture, compare_captures
from rabbitmq_management_sdk.topology import NodeId, NodeKind, RoutingCondition, RoutingContract

before = AuditCapture.load(Path("before.json"))
after = AuditCapture.load(Path("after.json"))

origin = NodeId("orders", "events", NodeKind.EXCHANGE)
worker = NodeId("orders", "worker", NodeKind.QUEUE)
contract = RoutingContract(
    "Empty key reaches worker",
    origin,
    "",
    (RoutingCondition.reaches_all({worker}),),
)
comparison = compare_captures(before, after, routing_contracts=[contract])

for binding in comparison.bindings.removed:
    print(binding.source.name, "->", binding.target.name, repr(binding.routing_key))

for outcome in comparison.routing_contracts:
    print(outcome.contract.name, outcome.before.verdict, "->", outcome.after.verdict)
    if outcome.before.gaps or outcome.after.gaps:
        print("Capture gaps:", outcome.before.gaps, outcome.after.gaps)
```

```text
events -> worker ''
Empty key reaches worker satisfied -> violated
```

You can pass auditors created with `ClusterAuditor.from_files()` or with
validated in-memory responses. `before_auditor.compare(after_auditor, ...)`
is the same operation with the auditor as the baseline. Auditors and bundles
can be mixed. The comparison reads the evidence already held by the inputs.

## Compare ordinary and topic permission declarations

A deployment changes the ordinary write pattern for `payments-api` in
`/payments` and removes that principal's topic grant on `events` in
`/staging`. Ordinary grants carry configure, write, and read patterns for a
vhost. Topic grants carry write and read patterns for an exchange in that
vhost. This example uses synthetic definitions and runs with the SDK
installed, without a broker.

```python
from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse


def capture(write: str, topics: list[dict[str, str]]) -> ClusterAuditor:
    definitions = ClusterDefinitionsResponse.model_validate({
        "global_parameters": [{"name": "internal_cluster_id", "value": "payments-broker"}],
        "vhosts": [{"name": "/payments"}, {"name": "/staging"}],
        "permissions": [{
            "user": "payments-api", "vhost": "/payments",
            "configure": "^$", "write": write, "read": "",
        }],
        "topic_permissions": topics,
    })
    return ClusterAuditor(definitions)


before = capture(r"^payments\.in$", [{
    "user": "payments-api", "vhost": "/staging", "exchange": "events",
    "write": r"^payments\.created$", "read": "^$",
}])
after = capture(r"^payments\.out$", [])
comparison = before.compare(after)

(edit,) = comparison.permissions.changed
assert edit.before and edit.after
print(edit.identity.vhost, edit.identity.principal, edit.before[0].write_pattern, "->", edit.after[0].write_pattern)

(removed,) = comparison.topic_permissions.removed
print(removed.identity.vhost, removed.identity.principal, removed.identity.exchange, "removed")
```

```text
/payments payments-api ^payments\.in$ -> ^payments\.out$
/staging payments-api events removed
```

Each `PermissionComparison` has `added`, `removed`, `changed`, and `ambiguous`
rows in vhost, principal, and (for topic grants) exchange order. Each
`PermissionChange` holds a `PermissionId` with the shared cluster ID and
the exact names. Its `before` and `after` tuples contain the distinct
`VhostPermission` or `VhostTopicPermission` values in pattern order.
The SDK compares literal pattern strings, including escapes and empty
strings. The results describe captured declarations. Effective access
requires separate evidence.

An empty tuple establishes absence for the identity within the shared scope.
An omitted section produces `permissions_not_captured` or
`topic_permissions_not_captured` on the affected side and prevents definitive
deltas for that category. Identical duplicate rows collapse to one declaration.
Conflicting rows appear in `ambiguous` with an `ambiguous_declaration` gap
on the affected side. If the opposite section is omitted, its values are
`None`. If the opposite section establishes absence, `added` or `removed`
also reports the identity. A pattern edit requires one distinct declaration
on each side. Auditors reconstructed from a trusted topology use the retained
grants and section flags, as do auditors replayed from sanitized bundles.
[Permissions inventory](vhost-permissions.md).

## Compare exposure fields and management tags

The `permission_exposure` result groups captured grant changes by principal.
An ordinary write pattern changing from `^events$` to `.*` produces the
same field transition for every account. An application can decide how to
review that transition using its own expectations for each identity.

Run this example with the SDK installed. It builds two synthetic captures
in memory and computes their comparison once. The application checks
ordinary write edits using its own mapping keyed by cluster, vhost, and
principal.

```python
from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import PermissionExposureComparison


def capture(write: str, *, capture_topics: bool) -> ClusterAuditor:
    payload: dict[str, object] = {
        "global_parameters": [{"name": "internal_cluster_id", "value": "example-broker"}],
        "vhosts": [{"name": "/events"}],
        "permissions": [
            {"vhost": "/events", "user": name, "configure": "", "write": write, "read": ""}
            for name in ("operator", "application", "service")
        ],
    }
    if capture_topics:
        payload["topic_permissions"] = []
    return ClusterAuditor(ClusterDefinitionsResponse.model_validate(payload))


def review(
    exposure: PermissionExposureComparison,
    expected_edits: dict[tuple[str, str, str], tuple[str, str]],
) -> None:
    for row in exposure.principals:
        for field in row.fields:
            identity = field.identity
            if identity.exchange is not None or field.field != "write" or field.kind != "pattern_changed":
                continue
            key = (identity.cluster_id, identity.vhost, identity.principal)
            expected = expected_edits.get(key)
            if expected is None:
                decision = "unassigned"
            elif expected == (field.before, field.after):
                decision = "expected"
            else:
                decision = "outside local policy"
            print(row.principal, field.field, repr(field.before), "->", repr(field.after), decision)


before = capture("^events$", capture_topics=True)
after = capture(".*", capture_topics=False)
facts = before.compare(after).permission_exposure
expected_edits = {
    ("example-broker", "/events", "operator"): ("^events$", ".*"),
    ("example-broker", "/events", "application"): ("^events$", "^event-v2$"),
}

print("Application review")
review(facts, expected_edits)
print("Capture gaps")
for section, evidence in (
    ("ordinary", facts.permissions_evidence),
    ("topic", facts.topic_permissions_evidence),
    ("users", facts.users_evidence),
):
    for side, gaps in (("before", evidence.before), ("after", evidence.after)):
        for gap in gaps:
            print(section, side, gap)

print("Updated application review")
expected_edits[("example-broker", "/events", "application")] = ("^events$", ".*")
review(facts, expected_edits)
```

```text
Application review
application write '^events$' -> '.*' outside local policy
operator write '^events$' -> '.*' expected
service write '^events$' -> '.*' unassigned
Capture gaps
topic after topic_permissions_not_captured
users before users_not_captured
users after users_not_captured
Updated application review
application write '^events$' -> '.*' expected
operator write '^events$' -> '.*' expected
service write '^events$' -> '.*' unassigned
```

Read `ordinary_vhosts_added` and `ordinary_vhosts_removed` for exact vhost
names and `topic_exchanges_added` and `topic_exchanges_removed` for exact
`(vhost, exchange)` pairs. The `before` and `after` counts cover the shared
vhost scope. An omitted grant section leaves its counts unavailable. Equal
counts can still describe different identities.

Each `PermissionFieldChange` contains the full grant identity, field name,
and original before and after patterns. Its `kind` is `grant_added`,
`grant_removed`, or `pattern_changed`. `None` establishes that the grant
was absent on that side. `""` is a captured string. `entered_wildcard`
and `left_wildcard` refer to the literal `.*` set. A conflicting identity
appears in `ambiguous_permissions` or `ambiguous_topic_permissions` with
the original candidate declarations. Its confirmed appearance or
disappearance can still be reported. Confirmed wildcard counts and field
transitions use unambiguous declarations. The results describe captured
text and scope. Operational access requires separate evidence.

`management_tags` reports membership changes or gaps once per principal at
cluster scope. When tags are known on both sides, `added` and `removed`
contain distinct tag names, and an explicitly untagged account has an empty
tag tuple. Unchanged known membership has no tag delta. Unavailable tags
leave both membership deltas `None`. The affected side records
`users_not_captured`, `user_not_declared`, or `ambiguous_declaration`.
A missing user declaration establishes a gap in tag evidence.

Rows are ordered by exact principal name and include grant changes,
conflicts, and relevant tag changes or gaps. Fields are ordered by grant
kind, vhost and exchange, then configure, write, and read as applicable.
Section evidence remains available with an empty result. A scope gap can
accompany confirmed changes inside the intersection. Management tags use
cluster evidence independently of that intersection. The comparison uses
the same retained evidence from file-loaded auditors, saved bundles, and
trusted topology transfer. [Single-capture exposure report](vhost-permissions.md#summarize-captured-permission-exposure).

## Compare concrete AMQP permission checks

Pass a `PermissionOperationBatch` as `permission_operations` to
`before.compare(after, ...)` or `compare_captures(before, after, ...)`.
Each `PermissionOperationComparison` row contains `before` and `after`
explanations for the same question, in caller order. Each side uses its
own capture version, grant patterns, resources, and vhost scope. A version
outside the [supported ranges](vhost-permissions.md#explain-concrete-amqp-permission-checks)
leaves that side `undetermined`. An out-of-scope side reports
`outside_vhost_scope`. Source and resource
identities use the comparison's cluster ID, including any explicit
mapping.

`changed` is `True` for a transition between `pass` and `fail`, and
`False` when both determined outcomes agree. It is `None` if either
side is `undetermined`. For example, removing an exact topic grant from
a complete section can change a publish question from `fail` to
`pass`. Omitting the section leaves the later result undetermined.
Each side retains gaps even if another check settles the conjunction.
For example, one capture can fail a topic-key check on a UTF-8 named
exchange while the other matches the key and retains an unsupported
ordinary name check. The later result is undetermined and `changed`
is `None`.
An unrelated binding can affect the routing graph without supplying
permission evidence for its predeclared exchange. Candidate patterns in
these explanations use field-level redaction. The separate
`permissions` and `topic_permissions` changes retain raw grant patterns.
With no batch, the `permission_operations` field is empty.
[Runnable offline example and assumptions](vhost-permissions.md#explain-concrete-amqp-permission-checks).

## Compare reachable queues for a publication

In this offline example, an unchanged grant allows publishing
`order.created` to `events`. Adding a matching binding makes `archive`
reachable. Omitting the earlier bindings leaves the earlier result for
`archive` undetermined.

```python
from rabbitmq_management_sdk import ClusterAuditor, compare_captures
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ClusterDefinitionsResponse,
)
from rabbitmq_management_sdk.topology import PermissionOperationBatch, PermissionOperationQuestion

vhost = "/orders"
key = "order.created"

def capture(targets: tuple[str, ...] | None) -> ClusterAuditor:
    definitions = {
        "rabbitmq_version": "4.3.8",
        "vhosts": [{"name": vhost, "metadata": {"default_queue_type": "classic"}}],
        "queues": [
            {"name": name, "vhost": vhost, "durable": True, "auto_delete": False}
            for name in ("orders", "archive")
        ],
        "exchanges": [{
            "name": "events", "vhost": vhost, "type": "topic", "internal": False,
            "durable": True, "auto_delete": False, "arguments": {},
        }],
        "policies": [],
        "permissions": [{
            "user": "publisher", "vhost": vhost, "write": "^events$", "read": "", "configure": "",
        }],
        "topic_permissions": [],
    }
    if targets is not None:
        definitions["bindings"] = [
            {
                "vhost": vhost, "source": "events", "destination": name,
                "destination_type": "queue", "routing_key": key, "arguments": {},
            }
            for name in targets
        ]
    return ClusterAuditor(ClusterDefinitionsResponse.model_validate(definitions))

batch = PermissionOperationBatch(
    protocol="amqp091",
    authorization_backend="rabbit_auth_backend_internal",
    questions=(PermissionOperationQuestion("publisher", vhost, "basic.publish", "events", routing_key=key),),
)
after = capture(("orders", "archive"))
known = capture(("orders",)).compare(after, cluster_id="orders-broker", publication_reachability=batch)
assert not known.permissions.changed and not known.topic_permissions.changed
(gain,) = known.publication_reachability
print("Confirmed gain", [queue.name for queue in gain.gained])

partial = compare_captures(capture(None), after, cluster_id="orders-broker", publication_reachability=batch)
(uncertain,) = partial.publication_reachability
print("Gain with omitted bindings", [queue.name for queue in uncertain.gained])
archive = next(change for change in uncertain.undetermined if change.queue.name == "archive")
print(archive.queue.name, archive.before, archive.after)
```

```text
Confirmed gain ['archive']
Gain with omitted bindings []
archive undetermined reachable
```

Both comparison entry points accept the batch as `publication_reachability`
and return one comparison per supplied question in caller order. Each row
preserves the full `before` and `after` explanations. Its `queues` rows
cover identities with established or conditional routes on either side.
`gained` and `lost` list confirmed transitions between `unreachable` and
`reachable`. `undetermined` contains queue rows with insufficient evidence
on either side. A permission failure can establish `unreachable` even
when the structural route still exists.

Each side uses its own capture scope. An excluded vhost leaves that
side undetermined, with any queue evidence from the covered side still
available. A missing cluster identity requires the same mapping as the
rest of the report. With no batch, this field is empty.

Conflicting exchange types at an intermediate hop leave the affected
branch open. A confirmed transition can still use an independent route
or other decisive evidence. For an observed origin with complete binding
and alternate-route evidence, zero bindings and unrelated bindings can
both establish that a queue is unreachable before its first matching
binding is added.
[Interpret publication evidence](exchange-routing-coverage.md#explain-which-queues-a-publication-can-reach).

## Compare vhost limits and captured queue counts

Both captures contain the same 18 queue declarations in `/pay`. The later
capture lowers `max-queues` from 30 to 20. The configured cap minus captured
declarations goes from 12 to 2. The `vhosts` and `queues` declaration
comparisons show no edits.

Run this example with the SDK installed. It builds two synthetic captures in
memory and runs without a broker.

```python
from rabbitmq_management_sdk import ClusterAuditor, compare_captures
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse


def capture(cap: int) -> ClusterAuditor:
    definitions = ClusterDefinitionsResponse.model_validate({
        "global_parameters": [{"name": "internal_cluster_id", "value": "payments-broker"}],
        "vhosts": [{"name": "/pay"}],
        "queues": [
            {
                "name": f"worker-{index}", "vhost": "/pay", "durable": True,
                "auto_delete": False, "arguments": {"x-queue-type": "classic"},
            }
            for index in range(18)
        ],
        "parameters": [{
            "vhost": "/pay", "component": "vhost-limits", "name": "limits",
            "value": {"max-queues": cap},
        }],
    })
    return ClusterAuditor(definitions)


comparison = compare_captures(capture(30), capture(20))
(row,) = comparison.vhost_capacity.vhosts
assert row.before is not None and row.after is not None
print(row.vhost, row.changed_fields)
for side, facts in (("before", row.before), ("after", row.after)):
    print(side, facts.max_queues.value, "-", facts.captured_queue_count, "=", facts.queue_limit_minus_captured_count)
```

```text
/pay ('max_queues',)
before 30 - 18 = 12
after 20 - 18 = 2
```

`VhostCapacityComparison.vhosts` contains rows with a confirmed input change,
missing evidence, or a declared vhost addition or removal, in exact vhost name
order within the shared scope. Each `VhostCapacityChange` has the resolved
`cluster_id`, the vhost name, and `before` and `after` facts. `changed_fields`
lists confirmed changes to `max_queues`, `max_connections`, or
`captured_queue_count`, even when the computed difference is unchanged.
`indeterminate_fields` lists inputs unavailable on either side. Confirmed
changes and gaps can appear in the same row.

Each side retains both `VhostLimit` values from the permissions inventory,
including their original statuses and integer values. Queue counts come from
distinct captured declarations across all types, including streams. A captured
queue section can establish zero for a represented vhost, including one with
only limit evidence. An omitted `queues` section gives `queues_not_captured`
in the affected side's `evidence`. Topology-only replay retains limits and
reports `definitions_not_captured` for count evidence. A side missing from
both inventories is `None`. Read `declaration_change` for `added` or `removed`
as established by the existing `vhosts` comparison.

`queue_limit_minus_captured_count` is arithmetic against the captured
declarations. It is available for `capped` and `blocked` limits with a
known count and can be negative. Live capacity and connection usage require
separate evidence. [Limit statuses and precedence](vhost-permissions.md#interpret-the-capture-evidence).

## Compare quorum resilience across captures

The three-member quorum queue `ledger` loses its modeled majority under a
zone failure after member `d` replaces `c`. In both captures the majority
threshold is two and all three configured members are reported online. In the
later capture, `a` and `d` share `zone-1`, so its loss leaves one member.

Run this example with the SDK installed. It builds synthetic definitions and
observations in memory and runs without a broker.

```python
from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse
from rabbitmq_management_sdk.topology import QuorumFailureScenario, QuorumResilienceComparisonRequest


declaration = {
    "name": "ledger", "vhost": "/pay", "durable": True, "auto_delete": False,
    "arguments": {"x-queue-type": "quorum"},
}
definitions = ClusterDefinitionsResponse.model_validate({
    "global_parameters": [{"name": "internal_cluster_id", "value": "payments-broker"}],
    "vhosts": [{"name": "/pay"}],
    "queues": [declaration],
})


def capture(last_member: str) -> ClusterAuditor:
    members = ["a", "b", last_member]
    observation = QueueResponse.model_validate({
        **declaration, "type": "quorum", "node": "a", "state": "running",
        "members": members, "leader": "a", "online": members,
    })
    return ClusterAuditor(definitions, queues=[observation], exchanges=[])


domains = {"a": "zone-1", "b": "zone-2", "c": "zone-3", "d": "zone-1"}
request = QuorumResilienceComparisonRequest(
    scenarios=[QuorumFailureScenario(failed_domains=("zone-1",))],
    before_failure_domains=domains,
    after_failure_domains=domains,
)
result = capture("c").compare(capture("d"), quorum_resilience=request).quorum_resilience
assert result is not None
(placement,) = result.queues
(impact,) = result.scenarios[0].queues
assert placement.before is not None and placement.after is not None
assert impact.before is not None and impact.after is not None
print("Left", placement.members_left, "Joined", placement.members_joined)
print("Required majority", placement.before.required_majority, "->", placement.after.required_majority)
print("Member majority after scenario", impact.before.member_majority_after_failure,
      "->", impact.after.member_majority_after_failure)
print("Reported online margin after scenario", impact.before.observed_failure_margin_after_failure,
      "->", impact.after.observed_failure_margin_after_failure)
```

```text
Left ('c',) Joined ('d',)
Required majority 2 -> 2
Member majority after scenario True -> False
Reported online margin after scenario 0 -> -1
```

Pass `quorum_resilience=request` to either entry point. Omitting the request
leaves `CaptureComparison.quorum_resilience` as `None` and skips evaluation.
An explicit request with no scenarios compares placement and any supplied
broker domain assignments. It returns a comparison even when there are no rows.

`queues` reports changed or unresolved placement in mapped queue identity
order within the shared vhost scope. Its side values include the retained
members, online members, leader, required majority, and observed online
margin. `members_joined` and `members_left` need known member lists on both
sides. For shared quorum queues, `fields.changed` lists edits between known
values. `gained` and `lost` mark evidence appearing or disappearing and
`unavailable` lists fields unknown on both sides. An explicit `online: []`
is a known empty list. An empty member list leaves membership unknown.

`failure_domains` reports changes in the caller's assignments for brokers
named by the in-scope placement evidence. A missing assignment is `None`.
`scenarios` groups queue changes and gaps by distinct normalized scenario.
The side values retain confirmed failed members, unmapped members, reported
leader loss, and surviving majority evidence independently. The
`member_majority_lost` and `observed_online_majority_lost` flags require
a known `True` to `False` transition. Partial domain maps can establish
this transition when all possible assignments give the same verdict on
each side, even if the exact online margins remain unknown.
Leader election and live availability
require separate evidence. [Scenario semantics](quorum-resilience.md#evaluate-explicit-failure-scenarios).

A missing side in a queue or scenario row means no quorum result for that
identity on that side. Queue rows report `declaration.kind` as `added`,
`removed`, or `type_changed` when captured definitions establish the change.
An omitted queues section keeps absence unresolved. A topology-only replay
can still compare shared retained placement and scenario evidence and reports
`definitions_not_captured` for declaration evidence.

## Compare policy contract outcomes

A queue can keep selecting the same policy when a deployment increases its
effective byte limit. Supply a policy contract to check both captures against
the same ceiling. This offline example uses in-memory definitions and queue
observations with the SDK installed.

```python
from rabbitmq_management_sdk import ClusterAuditor, QueueResponse
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import (
    ConfigurationValue,
    NodeId,
    NodeKind,
    PolicyCondition,
    PolicyContract,
    PolicyId,
    PolicyKind,
)

vhost = "orders"
queue = {
    "name": "worker",
    "vhost": vhost,
    "durable": True,
    "auto_delete": False,
    "arguments": {"x-queue-type": "classic"},
}
observation = QueueResponse.model_validate({
    **queue,
    "type": "classic",
    "state": "running",
    "node": "rabbit@captured",
    "policy": "budget",
    "operator_policy": None,
})


def capture(byte_cap: int) -> ClusterAuditor:
    definitions = ClusterDefinitionsResponse.model_validate({
        "rabbitmq_version": "4.3.8",
        "global_parameters": [{"name": "internal_cluster_id", "value": "orders-broker"}],
        "vhosts": [{"name": vhost}],
        "queues": [queue],
        "policies": [{
            "name": "budget",
            "vhost": vhost,
            "pattern": "^worker$",
            "apply-to": "queues",
            "priority": 10,
            "definition": {"max-length-bytes": byte_cap},
        }],
        "parameters": [],
    })
    return ClusterAuditor(definitions, queues=[observation], exchanges=[])


contract = PolicyContract(
    "Worker selects budget and fits within 4 KiB",
    NodeId(vhost, "worker", NodeKind.QUEUE),
    (
        PolicyCondition.selects_policy(PolicyId(vhost, "budget", PolicyKind.REGULAR)),
        PolicyCondition.byte_limit_at_most(4_096),
    ),
)
(outcome,) = capture(2_048).compare(capture(8_192), policy_contracts=[contract]).policy_contracts
print(outcome.before.verdict, "->", outcome.after.verdict)
assert outcome.before.result is not None and outcome.after.result is not None
before_limit = outcome.before.result.conditions[1].evidence
after_limit = outcome.after.result.conditions[1].evidence
assert isinstance(before_limit, ConfigurationValue) and isinstance(after_limit, ConfigurationValue)
print(before_limit.value, "->", after_limit.value)
```

```text
satisfied -> violated
2048 -> 8192
```

Each `PolicyContractComparison` holds the contract and two immutable
`PolicyContractOutcome` values. Inspect `outcome.before.result.conditions` or
`outcome.after.result.conditions` for the evaluated predicates and retained
selection or configuration evidence. Each side applies the ordinary policy
contract rules, including distinct unknown, unset, and inapplicable values.
An observation-only queue can satisfy a selection condition. A topology-only
auditor can supply the evidence retained on its graph after trusted transfer.
[Policy contract rules](policy-inventory.md#check-caller-defined-policy-contracts)

The same `policy_contracts` batch accepts [quorum delivery conditions](policy-inventory.md#check-quorum-delivery-policy-contracts).
For example, a change from a delivery limit of 5 to unlimited changes
`PolicyCondition.delivery_limit_at_most(5)` from `satisfied` to `violated`,
even when the queue still selects the same policy.

## Review effective changes after a policy edit

A queue can keep selecting `retention` while its effective message TTL drops
from one hour to one minute. `effective_queue_settings.changed` identifies
the affected queue and gives both resolved values with their available evidence.
For example, an operator byte cap can keep a queue's effective size limit
steady while its selected regular policy changes that limit. The effective
comparison leaves out settings whose status and value stay the same.

Run this example with the SDK installed. It builds two in-memory snapshots
with a broker-reported selection of `retention` on each side.

```python
from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse


def capture(ttl_ms: int) -> ClusterAuditor:
    queue = {
        "name": "orders.q",
        "vhost": "/orders",
        "durable": True,
        "auto_delete": False,
        "arguments": {"x-queue-type": "classic"},
    }
    definitions = ClusterDefinitionsResponse.model_validate({
        "rabbitmq_version": "4.3.8",
        "global_parameters": [{"name": "internal_cluster_id", "value": "orders-broker"}],
        "vhosts": [{"name": "/orders"}],
        "queues": [queue],
        "policies": [{
            "name": "retention",
            "vhost": "/orders",
            "pattern": r"^orders\.",
            "apply-to": "queues",
            "priority": 10,
            "definition": {"message-ttl": ttl_ms},
        }],
        "parameters": [],
    })
    observation = QueueResponse.model_validate({
        **queue,
        "type": "classic",
        "state": "running",
        "node": "rabbit@captured",
        "policy": "retention",
        "operator_policy": None,
    })
    return ClusterAuditor(definitions, queues=[observation], exchanges=[])


comparison = capture(3_600_000).compare(capture(60_000))
for row in comparison.effective_queue_settings.changed:
    print(row.queue.name, row.setting, row.before.value, "->", row.after.value)
```

```text
orders.q message_ttl_ms 3600000 -> 60000
```

`QueueSettingChange` rows cover queues in both topologies within the shared
vhost scope. Settings include queue length and byte limits, overflow, message
TTL, queue expiry, stream age and byte retention, the configured dead-letter
exchange, and [quorum delivery settings](#compare-quorum-delivery-configuration).
Values reuse the queue resolvers and the normalized dead-letter
configuration. The default exchange is represented by the empty string.
Routing contracts cover queue destinations reached through exchanges. Use the
declaration and selection comparisons to investigate the source of a change,
which can include a policy edit, a queue argument, or a broker version change.
[Queue setting resolution](queue-limits.md#how-effective-settings-are-resolved).

Read `effective_queue_settings.unavailable` when either value is unknown or
opaque. A captured quorum message TTL or queue expiry can produce a change
with `observed_queue_argument` evidence when the definitions argument map was
omitted. Older saved observations may lack either duration after serialization.
Those values appear in `unavailable` when the comparison needs that observation.
An explicit `x-dead-letter-exchange: null` or conflicting dead-letter
exchange values put the setting in `unavailable` with the captured evidence.
An independently captured exchange can confirm a literal target name in the
same vhost. Redaction placeholders remain unavailable. An `unset` value
records established absence, and `not_applicable`
records a setting outside that queue type's supported features. `changed` and
`unavailable` are ordered by queue identity and setting name. Queue additions
and removals remain in the `queues` declaration comparison.

## Compare quorum delivery configuration

Suppose the quorum queue `worker` in vhost `orders` keeps selecting the same
policy as its delivery limit falls from 20 to 5. The comparison reports
the lower limit for `worker`. A second queue that sets `x-delivery-limit`
to 1 keeps its effective limit and produces no change for that setting.

With the SDK installed, save [two audit captures](capture-contract.md#collect-save-and-replay-an-audit-capture)
from the same cluster as `before.json` and `after.json`. This example assumes
both include the cluster ID, broker version and selected policy evidence.

```python
from pathlib import Path

from rabbitmq_management_sdk import AuditCapture, compare_captures

before = AuditCapture.load(Path("before.json"))
after = AuditCapture.load(Path("after.json"))
settings = compare_captures(before, after).effective_queue_settings
for row in settings.changed:
    if row.setting == "delivery_limit":
        print(row.queue.vhost, row.queue.name, row.before.value, "->", row.after.value)
```

```text
orders worker 20 -> 5
```

When both captures identify a queue as a quorum queue, the comparison
includes eight fields from [quorum delivery configuration](quorum-queue-auditing.md#values-and-evidence).

| Settings | What to check |
| --- | --- |
| `delivery_limit`, `delivery_count_basis` | A negative limit means unlimited. An upgrade from 4.2 to 4.3 or 4.4 changes the basis from `acquired` to `failed` even if the limit is unchanged. |
| `delayed_retry_type`, `delayed_retry_min`, `delayed_retry_max` | The effective retry selector and bounds in milliseconds. A missing maximum can inherit the minimum. |
| `consumer_timeout`, `consumer_disconnected_timeout` | Queue-level timeouts in milliseconds. An uncaptured global default leaves that timeout unknown. |
| `effective_dead_letter_strategy` | The strategy after accounting for the exchange and overflow. A request for `at-least-once` can resolve to `at-most-once`. |

Inspect `row.before.evidence` and `row.after.evidence` to trace a value to
arguments, policies, defaults, or a derived rule. A change to a requested
setting alone produces no change row if the effective status and value
stay the same. The comparison still reports `overflow` and
`dead_letter_exchange` separately.

On 4.2, delayed retry and queue-owned timeouts are `not_applicable`. Moving
from that status to a known value counts as a change. If either side is
unknown, inspect `settings.unavailable` and each side's `uncertainties`.
Missing timeout defaults can make `settings.indeterminate` true even when
the delivery limit change is confirmed. A topology without retained quorum
configuration leaves these settings unknown.

## Compare stream configuration evidence

Both definitions exports declare an initial offset of zero for the stream
`events/history`. The second queue observation reports 42. To see the
disagreement, compare the two inputs for that stream. This example uses
in-memory captures and needs only the installed SDK.

```python
from rabbitmq_management_sdk import ClusterAuditor, QueueResponse, compare_captures
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ClusterDefinitionsResponse,
)


def snapshot(observed_offset: int) -> ClusterAuditor:
    arguments = {"x-queue-type": "stream", "x-stream-initial-offset": 0}
    queue = {
        "name": "history",
        "vhost": "events",
        "durable": True,
        "auto_delete": False,
        "arguments": arguments,
    }
    definitions = ClusterDefinitionsResponse.model_validate({
        "global_parameters": [{"name": "internal_cluster_id", "value": "example"}],
        "rabbitmq_version": "4.4.2",
        "queues": [queue],
        "policies": [],
        "parameters": [],
    })
    observed = QueueResponse.model_validate({
        **queue,
        "type": "stream",
        "node": "rabbit@captured",
        "state": "running",
        "policy": None,
        "operator_policy": None,
        "arguments": {**arguments, "x-stream-initial-offset": observed_offset},
    })
    return ClusterAuditor(definitions, queues=[observed], exchanges=[])


result = compare_captures(snapshot(0), snapshot(42))
evidence = result.stream_configuration_evidence
for row in evidence.changed:
    print(row.setting, row.before.observed_argument.value, "->", row.after.observed_argument.value)
    print("declared", row.after.declared_argument.value, "conflict", row.after.arguments_conflict)
    print("applied", row.after.status)
assert result.effective_queue_settings.changed == ()
```

```text
stream_initial_offset 0 -> 42
declared 0 conflict True
applied unknown
```

`stream_configuration_evidence` covers `stream_initial_offset` and
`stream_max_segment_size_bytes` for queues identified as streams in both
captures within the shared vhost scope. Rows are ordered by queue identity
and setting. Each row has a `before` and an `after` with separate
`declared_argument` and `observed_argument` values. For segment size,
inspect each side's `evidence` for the selected policy name and current
policy values. A policy can legitimately differ from the declaration.
If either policy source reports a null or malformed size, the row appears
in `unavailable` even if the other source provides an integer.

The three collections can overlap.

| Collection | When a row appears |
| --- | --- |
| `changed` | The retained inputs, sources, applicability or uncertainty changed. Gaining or losing an observation counts. |
| `conflicts` | Either capture contains a disagreement between the arguments or other conflicting evidence, such as a mismatch between the selected and effective policies. A persistent conflict appears here even if nothing changed. |
| `unavailable` | Either side has an unknown input or a gap such as an uncaptured policy selection. A captured null is unknown. An inspected map that omits the key is `unset`. |

Conflicts, unavailable inputs and scope or queue-section gaps make
`evidence.indeterminate` true. Missing creation history alone still allows
the comparison. Even matching inputs cannot establish what the broker
applied at creation. RabbitMQ 4.2 and 4.3 can echo an initial offset while
the applied setting is `not_applicable`.
[Stream input and version rules](queue-limits.md#read-captured-stream-initial-offsets)

Use `effective_queue_settings` for age and total byte retention and
`queues` for declaration changes. A shared queue identity can refer to a
stream recreated under the same name between captures.

## Read the comparison

| Result field | Evidence and order |
| --- | --- |
| `vhosts`, `queues`, `exchanges`, `shovels`, `regular_policies`, `operator_policies` | Added and removed identities from captured definitions. The `attributes` rows name changed or unavailable fields for identities present on both sides. Queue and exchange shapes use captured declaration arguments and flags. Vhosts compare their default queue type, regular policies compare their selector and definition fields, and operator policies compare their captured configuration. Shovels report endpoint and acknowledgement changes under `value` and name the supported transfer settings that changed. A shovel URI comparison uses its credential-free capture form. |
| `bindings` | Added and removed binding edges in canonical edge order. Endpoints, destination kind, routing key, and the complete argument map form the identity. Parallel bindings stay distinct. An argument change removes one binding identity and adds another. |
| `permissions`, `topic_permissions` | Separate added, removed, changed, and ambiguous grant declarations in the shared vhost scope. Topic identity includes the exchange. Each section has independent presence evidence. |
| `permission_exposure` | Scoped grant identities, literal field transitions, counts, and conflicts by principal, plus cluster-level management tag evidence. |
| `permission_operations` | Opt-in before and after explanations for the same concrete AMQP examples, with per-side evidence and outcomes in caller order. |
| `publication_reachability` | Opt-in comparisons of the same publications, with per-side permission and routing evidence, confirmed queue gains and losses, and undetermined queue rows. |
| `vhost_capacity` | Vhost queue and connection limits, distinct captured queue counts, and the signed queue limit minus count. Rows retain independent changes and gaps within the shared scope. |
| `quorum_resilience` | Opt-in comparison of retained quorum placement, caller domain assignments, and modeled failure scenarios within the shared vhost scope. An omitted request gives `None`. |
| `policy_selections` | Observed regular and operator selection changes for queues and exchanges represented in both inventories. Explicit null records no selection. A missing selector goes into `unavailable`. |
| `effective_queue_settings` | Changed or unavailable resolved settings for shared queues, including quorum delivery configuration, with before-and-after values and resolution evidence. |
| `stream_configuration_evidence` | Changed, conflicting and unavailable initial offset and segment size inputs for shared streams, ordered by queue identity and setting. |
| `routing_contracts` | Before and after outcomes in the order you supplied the contracts. Each evaluated outcome contains the usual routing result with condition verdicts, destinations, and routing issues. An outcome blocked by capture evidence reports `undetermined` with its `gaps`. |
| `policy_contracts` | Before and after verdicts in caller order, with each condition's policy selection or effective setting evidence. An outcome outside that side's vhost projection has no `result` and reports `undetermined` with an `outside_shared_scope` gap. |

Identity uses the broker's `internal_cluster_id`. A captured name, label, or
host does not establish identity. `AuditCapture` checks the manifest against
the definitions before replay, so a loaded bundle and its reconstructed auditor
use the same definition identity. [Bundle validation contract](capture-contract.md#bundle-format-and-publication)

If either input lacks an ID, pass
`cluster_id="your-explicit-mapping"` to affirm that both came from the same
cluster. Use the captured ID as the mapping when one side already has it.
Conflicting captured IDs raise `TopologyAnalysisError`, even with a mapping.
Contract resource IDs with an omitted cluster ID use the comparison's
cluster ID, including the queue and expected policy or exchange in a policy
contract. Reported declarations, grants, bindings, policy selections, and routing
destinations also use that identity.

Pass `before_vhosts` and `after_vhosts` for manually assembled projections
of cluster-wide responses. The comparison reports identity changes inside
their intersection. If the scopes differ, affected categories are
indeterminate outside that intersection. Each side can evaluate a contract
when its scope covers the routing origin or policy contract queue. A
vhost-specific Management API definitions export has a different schema.

Read a category's `indeterminate` flag alongside its changes. If either
definitions section is omitted, an empty change list says nothing about
additions or removals in that category. An explicit empty section can
establish removals within the shared scope. A missing or redacted argument
map prevents comparison of bindings sharing its endpoints and routing key.
An omitted bindings section gives ordinary exchange contracts an `undetermined`
outcome with the `bindings_not_captured` gap. Standalone and aggregate routing
contracts use the section presence retained by the graph. A headers binding
with unavailable arguments leaves its matching decision uncertain.
Default-exchange contracts use implicit queue routes.

Reported declaration attributes describe the retained wire fields. An
explicit null differs from a missing field, and capture-local redaction
tokens cannot establish equality across captures. A redacted shovel transfer
setting is indeterminate. Supplemented exchanges and runtime statistics provide
other audit evidence and do not count as declarations. A topology-only auditor
can supply retained grants, policy observations, and effective queue settings. The
effective comparison reports the available queue setting changes alongside the
missing definitions gap. Categories that read wire definitions and capture-backed routing
outcomes are indeterminate without the original section presence.

The comparison cannot establish cluster visibility or atomicity for
sequential reads. Record account visibility, collection scope, and timing
when interpreting a change. [Capture and evidence contract](capture-contract.md)
