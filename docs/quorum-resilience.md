# Audit quorum resilience on RabbitMQ 4.2, 4.3, and 4.4

An `orders` queue with three members needs two for a majority. If all three
are reported online, the observed failure margin is one. If two members share
a zone, losing that zone leaves one member. If just the leader is lost, two
members remain and the scenario separately records the loss of the captured
leader. Election completion, member connectivity, and current availability
require live evidence. See [RabbitMQ 4.2 quorum queues](https://www.rabbitmq.com/docs/4.2/quorum-queues#leader-election-and-failure-handling),
[RabbitMQ 4.3 quorum queues](https://www.rabbitmq.com/docs/4.3/quorum-queues#leader-election-and-failure-handling),
and [network partitions on 4.3](https://www.rabbitmq.com/docs/4.3/partitions).

## Capture and interpret the evidence

Save cluster-wide definitions and the complete queue and exchange observations
from one broker and capture window. Include the Management API fields
`members`, `leader`, and `online` in the queue observations. Their RabbitMQ
formatters use a view of running brokers for `online` and can report a
stored leader when the current leader lookup fails. The calculations use the
captured member list, which does not expose Raft voter transitions. See the
[capture contract](capture-contract.md),
[4.2.8 formatter](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.8/deps/rabbit/src/rabbit_quorum_queue.erl#L1864-L1900),
and [4.3.6 formatter](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.6/deps/rabbit/src/rabbit_quorum_queue.erl#L2174-L2209).

`QueueNode.quorum_placement` retains sorted member and online-member tuples
and the reported leader name. Omitted or null lists become `None`.
An empty member list preserves the empty capture and leaves
`replication_factor` unknown. An empty online list records zero reported
online members. An omitted, null, or empty leader leaves the identity
unknown. Placement survives `from_topology()` and trusted, compatible-version
pickle transfer. It is attached to the queue as metadata. The routing graph
still represents exchanges, queues, shovels, and message routes.

Call `ClusterAuditor.quorum_resilience()` for a frozen `QuorumResilienceReport`,
also available at `auditor.audit().quorum_resilience`. It has one `queues`
entry per declared quorum queue. Each entry exposes the complete queue node
in `queue` and calculates these fields from its evidence.

| Field | Meaning |
| --- | --- |
| `required_majority` | `N // 2 + 1` for a known group of `N` members. |
| `theoretical_failure_tolerance` | `N - required_majority`, assuming all members start online. Sizes 1 through 5 have tolerances 0, 0, 1, 1, and 2. |
| `observed_online_majority` | Whether the captured online count reaches the threshold, or `None` if either input is unknown. |
| `observed_failure_margin` | Reported online count minus the required majority. Zero means exactly enough, a negative value is the shortfall, and `None` means unknown. |

`brokers` lists known member placements and reported leader placements with
queue identities and counts. Counts can be partial when evidence is missing
for any queue. The optional `failure_domains` map uses exact broker node names
as keys and caller-defined zone, rack, or other shared-failure labels as values.
A broker without a map entry has `failure_domain=None`.

## Group members by the configured placement tag

On RabbitMQ 4.4, `QuorumQueueResilience.member_placement_tag` exposes the
current tag key and its `ConfigurationValue` evidence. The selected operator
policy takes precedence over the selected regular policy, and the merged
policy takes precedence over `x-member-placement-tag`. A captured effective
policy can fill in missing selection evidence. A selected null, empty, or
redacted key leaves the result unknown even if the effective map omits the
key or supplies a value. A valid selected operator key still overrides an
invalid regular key. A contradiction with resolved policy evidence also
leaves the key unknown. The SDK uses the broker's selected
policy names to resolve the declarations.
[RabbitMQ 4.4.2 policy merge](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_quorum_queue.erl#L281-L284),
[placement key lookup](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_queue_location.erl#L315-L324)

If neither policy nor argument supplies a key, RabbitMQ checks its
`quorum_queue_member_placement_tag` application setting. Supply
`quorum_placement_default=QuorumPlacementDefault("az")` when building or
loading an auditor if you captured that setting for this placement context.
`QuorumPlacementDefault(None)` records that the captured setting was unset.
Omitting the evidence leaves the fallback unknown. Supply this setting
separately from the standard definitions export. The resolved evidence lives
on `QueueNode.quorum_member_placement_tag` and survives trusted topology
transfer. RabbitMQ 4.2 and 4.3 mark this setting inapplicable.
[4.4.2 application setting lookup](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_queue_location.erl#L315-L324)

Pass `node_tags` to `quorum_resilience()` or `audit()` as
`QuorumNodeTag(broker, key, value)` observations from the same capture window.
The audit matches the exact broker name from `members` and the exact resolved
tag key. These observations are independent of the `failure_domains` map
used by explicit caller scenarios. Repeating an identical observation has
no effect. Missing values, explicit nulls, conflicting observations, and
redaction placeholders such as `[redacted 1]` leave members unmapped.
The SDK masks credential-like placement keys and node-tag values as
`[redacted]` in audit evidence. `placement_domains` retains the relevant observations,
the unmapped and conflicting member names, and known groups in domain order.
When membership is unavailable, `unmapped_members` is `None` and the group
list is empty. For manually constructed nodes, grouping requires explicit
placement configuration.

Each group reports its member count, any captured leader in the group, and
its reported online members when available. `remaining_member_count` and
`remaining_online_count` describe loss of that single domain. The `loss`
outcome tests the remaining configured and reported-online groups against
the original majority. If two of three members are in the lost domain, the
third cannot form a majority alone, even if its location is unknown.
Members sharing a domain indicate concentration.
Evaluating a policy violation requires a placement requirement and enough
evidence to apply it. Current intent and tag data describe the capture window.
RabbitMQ chooses initial members at declaration time. Establishing placement
intent at creation requires evidence from that time.
[RabbitMQ 4.4.2 declaration-time placement](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_quorum_queue.erl#L348-L371)

Run this synthetic three-member example with the SDK installed. The two
members tagged `west` leave one survivor when that domain is lost.

```python
from rabbitmq_management_sdk import ClusterAuditor, QueueResponse
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
from rabbitmq_management_sdk.topology import QuorumNodeTag

arguments = {"x-queue-type": "quorum", "x-member-placement-tag": "az"}
declaration = {"name": "orders", "vhost": "/", "durable": True, "auto_delete": False, "arguments": arguments}
definitions = ClusterDefinitionsResponse.model_validate({
    "rabbitmq_version": "4.4.2", "queues": [declaration], "policies": [], "parameters": [],
})
members = ["rabbit@a", "rabbit@b", "rabbit@c"]
queue = QueueResponse.model_validate({
    **declaration, "type": "quorum", "node": members[0], "state": "running",
    "members": members, "online": members, "leader": members[0],
})
auditor = ClusterAuditor(definitions, queues=[queue], exchanges=[])
(result,) = auditor.quorum_resilience(node_tags=[
    QuorumNodeTag("rabbit@a", "az", "west"),
    QuorumNodeTag("rabbit@b", "az", "west"),
    QuorumNodeTag("rabbit@c", "az", "east"),
]).queues
assert result.required_majority == 2 and result.placement_domains is not None
for group in result.placement_domains.groups:
    print(group.domain, group.member_count, group.remaining_member_count, group.loss.member_majority_after_failure)
```

```text
east 1 2 True
west 2 1 False
```

## Evaluate explicit failure scenarios

Pass one or more `QuorumFailureScenario` values to either facade method. Each
scenario removes the union of `failed_nodes` and brokers in `failed_domains`
from both the configured and the reported online groups. The original
majority threshold still applies. A failure here models loss of members,
and does not change the configured group or prescribe replica removal.

- `affected_queues` lists queues with a confirmed affected member, reported
  online member, or reported leader. The per-queue `affected` is `None` if
  the available evidence cannot settle whether any replica would be lost.
- `leader_failed` evaluates the reported leader independently of the
  majority, including when membership is unknown.
- `failed_members` retains confirmed losses among configured members.
  `unmapped_members` identifies configured members whose domains are needed
  and unknown. Both fields are `None` if configured member identities are
  unavailable.
- `member_majority_after_failure` uses the surviving configured members.
  `observed_online_majority_after_failure` and
  `observed_failure_margin_after_failure` use only the surviving reported
  online members. A majority survives if confirmed survivors reach the
  threshold. It is lost if even counting all unmapped members as survivors
  falls short. Otherwise the outcome is unknown. An exact count or margin
  remains unknown when it depends on an unmapped member. Missing online
  evidence leaves the online outcome unknown. Explicitly failed brokers
  need no domain assignment.

Queue results use canonical queue identity order and broker names are sorted
lexically. Equivalent scenarios are deduplicated and sorted by their
failed-node and failed-domain tuples.

Run this example from the repository root with the RabbitMQ 4.3.8
`complex-topology` profile. The caller assigns the profile's one broker to
`demo-zone`. The example shows `route.quorum`, which has an observed failure
margin of zero and loses its majority in the scenario.

```python
from pathlib import Path

from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.topology import QuorumFailureScenario

capture = Path("tests/integration/topology_profiles/captures/4.3.8/complex-topology")
auditor = ClusterAuditor.from_files(
    capture / "full-export-definitions.json",
    queues_path=capture / "queues.json",
    exchanges_path=capture / "exchanges.json",
)
report = auditor.quorum_resilience(
    failure_domains={"rabbit@profile-4-3-8": "demo-zone"},
    scenarios=[QuorumFailureScenario(failed_domains=("demo-zone",))],
)
result = next(
    result
    for result in report.queues
    if (result.queue.id.vhost, result.queue.id.name) == ("topology-demo.routing", "route.quorum")
)
impact = next(impact for impact in report.scenarios[0].queues if impact.queue == result.queue.id)
print(result.queue.id.name, result.required_majority, result.observed_failure_margin)
print(impact.queue.name, impact.member_majority_after_failure)
```

```text
route.quorum 1 0
route.quorum False
```

## Compare placement over time

An optional `QuorumResilienceComparisonRequest` applies the same scenarios to
both captures, using separate caller-supplied broker domain mappings. The
comparison uses the same majority calculation and reports placement edits,
domain-assignment changes, and scenario evidence independently. An explicit
empty scenario list compares placement without modeling a failure.
[Runnable offline comparison](capture-comparison.md#compare-quorum-resilience-across-captures).

## Verification

Capture tests replay the RabbitMQ 4.2.9 queue listings with and without
statistics and the 4.3.8 and 4.4.2 complex profiles. These are single-broker
captures. Unit tests exercise one- through
five-member groups, correlated zone loss, leader loss, incomplete placement,
and trusted graph transfer using explicit multi-broker inputs. See the
[capture tests](../tests/integration/test_quorum_resilience_captures.py) and
[scenario tests](../tests/unit/test_quorum_resilience.py).

The [4.4.2 placement replay](../tests/integration/quorum-configuration/4.4.2/README.md#member-placement-tag-replay)
establishes configuration and observed membership on one broker. Synthetic
tests provide the multi-broker tag layouts for the loss calculations.

The separate three-node 4.4.2 probe declares a quorum queue with an explicit
initial group size of three and verifies the broker echoes the argument.
It stops the RabbitMQ application on the observed disposable leader with
`rabbitmqctl stop_app`, then takes a capture from a survivor. The new leader
is one of the other two online members. The required majority stays at two
and the observed margin falls from one to zero. Live reads verify messages
published before and after the stop. Offline replay checks the recorded
placement and majority from each bundle.
[Captures and provenance](../tests/integration/topology_profiles/captures/4.4.2/quorum-failover)
· [Reproduction commands](../tests/integration/topology_profiles/README.md#replay-benchmark-and-recapture)
· [RabbitMQ CLI reference](https://www.rabbitmq.com/docs/man/rabbitmqctl.8#stop_app).
