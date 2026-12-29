# SDK documentation

For installation and management API examples, see the [SDK README](../README.md).
To try topology auditing without a broker, [replay saved responses](topology-auditing.md#audit-from-files)
or [build a four-resource example graph](topology-graph-construction.md#a-small-runnable-example).

## Topology auditing

- [Read an audit report](topology-auditing.md) and interpret structural cycles,
  possible message loops, and missing routes.
- [Compare before and after captures](capture-comparison.md), including changes
  to declarations, bindings, [ordinary and topic grants](capture-comparison.md#compare-ordinary-and-topic-permission-declarations),
  observed policy selections, effective queue settings, and routing and
  policy contract outcomes.
- [Compare permission exposure fields and management tags](capture-comparison.md#compare-exposure-fields-and-management-tags).
- [Explain concrete AMQP permission checks](vhost-permissions.md#explain-concrete-amqp-permission-checks) and [compare the same examples across captures](capture-comparison.md#compare-concrete-amqp-permission-checks).
- [Compare reachable queues for a publication](capture-comparison.md#compare-reachable-queues-for-a-publication) using both permission and routing evidence.
- [Compare vhost limits and captured queue counts](capture-comparison.md#compare-vhost-limits-and-captured-queue-counts).
- [Trace configured paths](topology-tracing.md) upstream or downstream from a
  queue, exchange, or shovel.
- [Check exchange routing and publication contracts](exchange-routing-coverage.md)
  for a given routing key.
- [Find redundant literal topic bindings](exchange-routing-coverage.md#find-redundant-literal-topic-bindings).
- [Check dead-letter exchange coverage](dead-letter-coverage.md) to see where a
  queue can republish rejected or expired messages.
- [Inspect shovel acknowledgements and transport](shovel-safety.md).
- [Read captured quorum delivery settings](quorum-queue-auditing.md), including
  retry, timeout, and delivery limits, or [compare them across captures](capture-comparison.md#compare-quorum-delivery-configuration).
- [Evaluate quorum placement and failure scenarios](quorum-resilience.md), including
  [RabbitMQ 4.4 placement-tag domains](quorum-resilience.md#group-members-by-the-configured-placement-tag).
- [Compare quorum placement and modeled failures across captures](capture-comparison.md#compare-quorum-resilience-across-captures).

## Configuration and inventory

- [Construct requests and parse responses](resource-models.md).
- [Create, list, configure, and delete streams over management HTTP](stream-lifecycle.md).
- [List configured dynamic shovels by virtual host](../README.md#shovels).
- [Configure quorum queues on RabbitMQ 4.3 and 4.4](quorum-queue-configuration.md).
- [Inspect queue limits](queue-limits.md), [classify stream retention](queue-limits.md#classify-stream-retention), and [read captured stream initial offsets](queue-limits.md#read-captured-stream-initial-offsets).
- [Compare stream configuration evidence](capture-comparison.md#compare-stream-configuration-evidence) to find changes or disagreements in initial offsets and maximum segment sizes.
- [Inventory captured vhost permissions and limits](vhost-permissions.md) and [look up a principal across vhosts](vhost-permissions.md#look-up-a-principal-across-vhosts).
- [Summarize captured grant scope and literal wildcard fields by principal](vhost-permissions.md#summarize-captured-permission-exposure).
- [Find resources that selected a policy](policy-inventory.md), review
  [catch-all coverage](policy-inventory.md#review-observed-coverage-of-a-catch-all-policy),
  inspect [potential priority ties](policy-inventory.md#review-potential-priority-ties),
  [compare tied policy settings](policy-inventory.md#compare-settings-in-a-potential-tie),
  review [policy shadowing](policy-inventory.md#review-policy-shadowing), and check
  [exchanges named by policies](policy-inventory.md#check-exchanges-named-by-a-policy).
- [Check caller-defined policy contracts](policy-inventory.md#check-caller-defined-policy-contracts)
  for selected policies, byte limits, configured dead-letter exchanges, and
  [quorum delivery settings](policy-inventory.md#check-quorum-delivery-policy-contracts).
- [Review binding durability and queue and topic binding redeclaration compatibility](declaration-compatibility.md).

## Capture and implementation reference

- [Collect, save, and replay a sanitized audit capture](capture-contract.md#collect-save-and-replay-an-audit-capture).
- [Fill missing queue policy fields from vhost listings](capture-contract.md#supplement-missing-queue-policies).
- [Replay and benchmark the 1,000-node and 5,000-node topology fixtures for RabbitMQ 4.2.9, 4.3.8, and 4.4.2](../tests/integration/topology_profiles/README.md).
- [See how the SDK builds a topology graph](topology-graph-construction.md).
- [Reproduce the focused RabbitMQ 4.4.2 capture evidence](../tests/integration/quorum-configuration/4.4.2/README.md).
- [Read known broker limitations](known-broker-limitations.md).
- [Find implemented audit capabilities and their tests](topology-auditing.md#implemented-capabilities-and-evidence).
