# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.11.0] - 2026-12-30

### Added

- Preserve declared and observed stream initial offsets in
  `QueueNode.queue_limits.stream_initial_offset` for offline audits.
- Compare declared and observed stream initial offsets and maximum segment
  sizes in `stream_configuration_evidence`. Review changes, conflicts and
  missing inputs separately from effective retention limits.
- Check effective quorum delivery limits, delayed retry selectors, consumer
  timeouts, and dead-letter strategies in policy contracts. The same conditions
  work in standalone audits, aggregate reports, and capture comparisons.
- Compare effective quorum delivery limits, counting rules, delayed retry,
  consumer timeouts, and dead-letter strategy in `effective_queue_settings`.
  Missing timeout defaults can now make this comparison indeterminate.
- Opt into `collect_audit_capture(supplement_queue_policies=True)` to fill
  missing queue policy fields from paginated vhost listings. Version 2
  captures record the extra reads and field sources. Default captures
  continue to use version 1.

### Fixed

- Reject inconsistent queue arguments when supplementing policy observations.
  Version 2 bundles also reject out-of-order read windows and broker version
  claims based solely on a branded product version.
- Keep contradictory delivery limits and retry bounds unknown when one policy
  selector is missing. Preserve invalid stream segment size evidence when
  the other policy source supplies a valid value.
- Reject booleans, floats and numeric strings in captured delivery limits,
  retry bounds and consumer timeouts in definitions and quorum queue reads.
- Reject booleans, floats and numeric strings in stream segment size
  observations to prevent false matches with integer declarations.
- Prevent dead-letter arguments and policies on streams from creating false
  routes and message loops in topology audits.
- Exclude policies with unsupported settings for a queue type when checking
  whether missing selections could affect routes or queue limits.
- Validate both retention settings before `set_stream_retention()` sends any
  HTTP requests. Byte limits must be nonnegative integers.
- Strip quorum priority and delayed-message statistics when collecting and
  loading audit captures.
- Accept raw and bracketed IPv6 management hosts and report invalid URLs as
  `TransportError`.

## [0.10.0] - 2026-12-27

### Added

- Verify existing v4 management APIs on RabbitMQ 4.4.2 and add it to the
  disposable live matrix alongside 4.2.9 and 4.3.9.
- Add sanitized RabbitMQ 4.4.2 replays for quorum configuration, queue limits
  and stream retention, declarations and bindings, and directional shovels.
- Add RabbitMQ 4.4.2 captures for the 1,000-node and 5,000-node topology
  profiles and a three-node quorum leader stop. Verify route parity across
  all saved versions and replay the observed quorum majority before and
  after the stop. [Topology fixtures](tests/integration/topology_profiles/README.md).
- Support `x-stream-initial-offset` on RabbitMQ 4.4 stream declarations and
  retain it in queue reads and saved captures. Writes with the argument reject
  known older brokers before sending the declaration.
- Support quorum member placement tag keys on RabbitMQ 4.4 queue declarations
  and regular and operator policies. Typed reads and captures retain the tag
  keys, and known older brokers are rejected before a write.
- Audit RabbitMQ 4.4 quorum placement domains using captured membership and
  offline node tags. Report current placement intent, member concentration,
  and the configured and observed-online majorities after each domain loss.
- Audit captured topic bindings for standalone `#` wildcard limits on a
  selected RabbitMQ target, with 4.4.2 as the default.

### Fixed

- Mask credential-like quorum placement keys and node-tag values in audit
  evidence. Keep redacted tags unmapped and preserve uncertainty when the
  selected placement policy contains an invalid or null key.
- Report a definite quorum majority or loss when partial domain mappings
  establish the result, even when the exact survivor count remains unknown.
- Resolve captured RabbitMQ 4.4 quorum delivery settings, queue limits,
  stream retention, and built-in shovel defaults. Quorum delivery limits
  use failed-delivery counting on 4.4, as on 4.3.
- Evaluate the supported subset of concrete AMQP permission checks on stable
  RabbitMQ 4.4.0 through 4.4.2. Publication reachability and capture comparison
  use the same patch-specific permission rules.

### Changed

- Run the 4.3 live suite on RabbitMQ 4.3.9 and include that patch release in
  the verified range for concrete permission checks.
- Verify running quorum delivery limits after policy changes and on-confirm
  shovel behavior after destination rejection on RabbitMQ 4.2.9, 4.3.9, and
  4.4.2. Cover both AMQP source protocols and record their broker-specific
  parking outcomes.
- Raise the minimum HTTPX2 and typing-extensions versions to 2.18.0 and
  4.16.0, respectively. Allow Pydantic 2.14.0 and build with uv_build 0.14.

## [0.9.0] - 2026-12-13

### Added

- Declare quorum queue byte limits, message TTL, and queue expiry through
  `QuorumQueueRequest` on RabbitMQ 4.2 and 4.3. Quorum request dictionaries now
  validate and send `x-max-length-bytes`, `x-message-ttl`, and `x-expires`,
  which earlier SDK releases ignored.
- Read RabbitMQ 4.3 quorum priority counts and delayed-message statistics
  through `QueueResponse`. The fields are optional on older brokers and
  responses that omit statistics.
- List queues by declaring user on RabbitMQ 4.3 with
  `client.queues.list_by_user()`. The SDK checks the broker version before
  requesting the endpoint.
- Compare policy contract outcomes across captures with `policy_contracts`.
  Each side reports its verdict and condition evidence for policy selection,
  effective byte ceilings, or configured dead-letter exchanges.
- Compare ordinary and topic permission declarations with `compare_captures()`
  and `ClusterAuditor.compare()`. Review added and removed grants, literal
  pattern changes, and conflicting declarations within shared vhosts.
  [Offline example](docs/capture-comparison.md#compare-ordinary-and-topic-permission-declarations).
- Summarize captured ordinary and topic grant scope per principal with
  `ClusterAuditor.permission_exposure()` and the aggregate audit. Review
  literal wildcard fields, source declarations, and conflicting candidates.
  [Offline example](docs/vhost-permissions.md#summarize-captured-permission-exposure).
- Compare captured permission exposure and management tags by principal.
  Review scoped grant changes, literal wildcard transitions, and tag evidence
  with the `permission_exposure` field on capture comparisons.
  [Offline example](docs/capture-comparison.md#compare-exposure-fields-and-management-tags).
- Compare virtual host limits and captured queue counts with the
  `vhost_capacity` field. Report the signed difference between a finite
  queue cap and captured declarations in the shared vhost scope.
  [Offline example](docs/capture-comparison.md#compare-vhost-limits-and-captured-queue-counts).
- Compare quorum placement and modeled resilience across captures. Apply
  the same failure scenarios with independent failure-domain mappings and
  review changes in known majority and failure margins.
  [Offline example](docs/capture-comparison.md#compare-quorum-resilience-across-captures).
- Explain the captured permission checks for `basic.publish`, `basic.consume`,
  and `queue.bind` or compare the same examples across captures. The opt-in
  analysis models the internal backend on RabbitMQ 4.2.0 through 4.2.9 and
  4.3.0 through 4.3.8 and reports missing evidence per check.
  [Permission guide](docs/vhost-permissions.md#explain-concrete-amqp-permission-checks).
- Report which queues a concrete publication can reach and compare confirmed
  gains and losses across captures. The opt-in analysis combines permission
  and routing evidence and retains uncertainty on each side.
  [Offline example](docs/capture-comparison.md#compare-reachable-queues-for-a-publication).

### Changed

- Validate operator policies once per graph construction and look up
  default-exchange destinations by queue identity to reduce audit work.
- Refresh the pinned broker fixtures with shared 1,000-node and 5,000-node
  profiles and quorum failover captures on RabbitMQ 4.2.9 and 4.3.8.
  Use the standalone complex profile files for general offline audit examples.
  [Topology fixtures](tests/integration/topology_profiles/README.md).

### Fixed

- Preserve `x-consumer-timeout` in RabbitMQ 4.2 classic and stream
  declarations. Quorum declarations keep the setting on both versions.
  Classic and stream declarations reject it before a write to a known 4.3
  broker.
- Preserve omitted binding evidence during route analysis so an incomplete
  capture leaves possible destinations undetermined.
- Retain conflicting dead-letter routing keys as uncertainty in the coverage
  report while preserving independently known exchange evidence.
- Reject inconsistent paginated queue and exchange listings in managers and
  audit captures instead of returning partial results.
- Retain broker-reported quorum queue message TTL and queue expiry in
  configuration audits.
- Validate saved capture manifest fields and check cluster and broker-version
  claims against the retained evidence. Replay compatible legacy branded
  bundles without using their product version as broker-version evidence.
  [Capture contract](docs/capture-contract.md#replay-legacy-branded-product-versions).

### Security

- Reject unsafe HTTP redirects for management writes and preserve the
  conditions on queue deletion through permitted redirects.
- Keep passwords, hashes, shovel URIs, and sensitive payloads out of affected
  model representations and management operation logs.

## [0.8.0] - 2026-12-06

### Added

- Audit captured permissions by principal with `ClusterAuditor.principal_lookup()`
  and `principal_permissions_inventory()`. Review management tags and ordinary
  and topic grants across vhosts. [Principal lookup example](docs/vhost-permissions.md#look-up-a-principal-across-vhosts).
- Find literal topic bindings covered by a wildcard binding on the same exchange
  and destination with `ClusterAuditor.redundant_topic_bindings()` and the aggregate
  audit. [Topic binding guide](docs/exchange-routing-coverage.md#find-redundant-literal-topic-bindings).
- Audit captured policies with `ClusterAuditor` and its aggregate report.
  `catch_all_policy_scopes()` shows broker-observed coverage and unavailable
  selection evidence for literal `.*` patterns. `potential_policy_priority_ties()`
  finds equal-priority declarations with identical patterns and overlapping
  scopes. `policy_shadowing()` shows the resource types covered by higher-priority
  policies with identical patterns. See the [policy audit guide](docs/policy-inventory.md).
- Compare effective settings for shared queues with `compare_captures()` and
  `ClusterAuditor.compare()`. Report before-and-after limits, TTL, stream
  retention, and configured dead-letter exchanges with their evidence, even
  when the broker-reported policy name stays the same.
- Audit dead-letter and alternate exchange references in captured policies with
  `ClusterAuditor.policy_exchange_references()` and the aggregate report. Check
  target presence within the policy's vhost even for policies without observed
  selections. A complete exchange listing can establish a missing target.
- Evaluate caller-defined queue policy contracts with
  `ClusterAuditor.evaluate_policy_contracts()` or the aggregate audit. Check a
  selected policy, an effective byte ceiling, or a configured dead-letter
  exchange, with per-condition evidence and verdicts.
- Compare supported routing, delivery, limits, and retention settings for
  potential policy priority ties with `ClusterAuditor.policy_priority_tie_consequences()`
  and the aggregate report. Declaration differences appear even when the
  capture has no observed selections for either policy.

### Fixed

- Accept finite fractional priorities when writing regular and operator
  policies, including through `set_stream_retention()`.
- Preserve fractional priorities in policy exports, responses, and topology
  findings. Reject coercion of malformed integer policy settings.
- Exclude incompatible queue types from policy shadowing and tie consequences
  when a key makes the whole declaration inapplicable. A higher-priority policy
  with `message-ttl` contributes no stream coverage. Tie reports retain
  broker-reported selectors.
- Treat empty regular and operator policy selectors as unavailable in replay,
  preserving explicit null as evidence that no policy was selected.
- Include binding argument capture evidence in topology equality and hashing.
- Report routing uncertainty for headers bindings with omitted argument maps.
- Preserve conflicting and explicitly null dead-letter exchange evidence in
  capture comparisons and policy contracts. Queue-limits metadata alone leaves
  the dead-letter exchange unknown. Edges to one exchange establish its identity
  even when their routing keys conflict.
- Use independently captured exchange names to compare literal targets that
  resemble credential text. Redacted policy targets remain undetermined even
  when an exchange has the same literal name.
- Reject Boolean `x-max-length-bytes` values in queue observations and
  definitions exports. Mark negative byte limits in hand-built graphs unknown
  during policy contract evaluation.
- Recover byte limits, classic queue TTL, and stream age from matching queue
  observations when the definitions export omits the argument map. Explicit
  definitions maps, including empty maps, take precedence.

## [0.7.0] - 2026-11-28

### Added

- List configured dynamic shovels in the client's virtual host with
  `client.shovels.list_by_vhost()`, including shovels without runtime status.
- Collect cluster-wide definitions and paired queue and exchange observations
  with `RabbitMQClient.collect_audit_capture()`. Save and replay a sanitized
  bundle with a versioned acquisition manifest.
- Compare same-cluster captures offline with `compare_captures()`, including
  declaration and binding changes, observed policy selections, and before and
  after routing contract outcomes.
- `ClusterAuditor.trace_topology()` follows captured edges upstream or
  downstream from a resource and reports path ends and depth cutoffs.
- Delete queues conditionally with `QueueDeleteOptions`, requiring an empty
  queue, no consumers, or both.
- List streams across virtual-host queue pages and update age and byte
  retention through a dedicated regular policy. See the
  [management HTTP example](docs/stream-lifecycle.md).
- Audit stream age and byte retention with `ClusterAuditor.stream_retention()`
  and inspect captured segment-size settings.

### Changed

- Verify stream retention policy updates, removal, and virtual-host isolation
  on RabbitMQ 4.2.9 and 4.3.8. Cover rejected updates and conflicting capture
  evidence in the SDK test suite.

### Fixed

- Discard malformed shovel resource values when collecting or loading audit
  captures. Compare captured shovel transfer settings by field.
- Validate stream retention ages using RabbitMQ's case-sensitive units in
  declaration and policy requests. Use `7D` for seven days.

## [0.6.0] - 2026-11-26

### Added

- RabbitMQ 4.3 quorum retry and timeout settings in queue and policy requests,
  with an audit of effective quorum delivery configuration.
- Quorum resilience analysis for captured replica placement, broker
  concentration, and modeled node failures.
- Routing contracts for required, forbidden, and exclusive destinations, plus
  direct dependency reports for queues and exchanges.
- Queue limit, retention, and overflow audits. Shovel audits report
  acknowledgement mode and endpoint transport.
- AMQP 1.0 shovel source consumer names on RabbitMQ 4.3.
- Binding durability and queue declaration compatibility audits for RabbitMQ
  4.3 upgrades, plus inventories of vhost permissions, limits, and policies.
- A [RabbitMQ 4.3.8 extreme topology capture and benchmark](https://github.com/brianmori/rabbitmq-management-sdk/tree/v0.6.0/tests/integration/rmq-4.3/extreme-topology)
  with 5,000 resource nodes, 4,986 edges, and expected audit results.

### Changed

- Moved the SDK's development status from Alpha to Beta.
- Documented RabbitMQ 4.2 and 4.3 as the supported broker series and pinned
  live tests to RabbitMQ 4.2.9 and 4.3.8. Saved captures retain their provenance.

### Fixed

- Queue, policy, operator-policy, and shovel writes reject known RabbitMQ
  4.3-only settings on older brokers with `UnsupportedBrokerFeatureError`
  before sending a request. The SDK uses the detected broker version or the
  configured version override.
- Routing contracts, exchange coverage, and dead-letter coverage preserve
  uncertainty when incomplete policy evidence or missing exchange arguments
  could hide an alternate route. Matching observations can recover an
  alternate argument omitted from a definitions export.
- Quorum delivery audits use captured queue observations when the definitions
  argument map is missing and report unknown settings when missing arguments
  or policy sections leave the default unconfirmed.
- Dead-letter routing uses captured classic and quorum queue arguments when the
  definitions export omits them. Coverage retains any captured DLX name and
  reports undetermined routing when the evidence cannot establish a route.
- Policy responses and definitions exports preserve legacy queue leader
  locator values, including `min-masters` in exported queue arguments.
- Shovel topology requires a valid direct URI form to confirm a hostless
  endpoint, preventing malformed URIs from adding false loop candidates.
- AMQP 1.0 shovel topology preserves the socket host, resolves query vhosts
  using broker decoding rules, and handles v1 and v2 address escapes separately.
  Malformed endpoint evidence leaves the affected hop unresolved.

## [0.5.0] - 2026-11-15

### Added

- Fanout results retain captured queue durability and expose derived direct
  target counts, durability counts, and quorum-member totals through the
  existing `fanout_exchange_bindings()` method and audit report. Partial
  membership evidence remains available; complete totals are `None` when
  target types or quorum memberships are unknown. Capacity thresholds remain
  caller policy.
- `ClusterAuditor.exchange_routing_coverage()` evaluates every contained
  exchange for an optional routing key, reporting possible destinations,
  no destination, or explicit uncertainty. The aggregate audit includes
  coverage with an unknown key. Results account for exchange chains and
  conditional alternate routes while preserving the existing degree-based
  `black_hole_exchanges()` contract. Nonempty header predicates remain
  undetermined.
- `ClusterAuditor.dead_letter_coverage()` reports effective DLX configuration
  and routing evidence for every captured queue, also included in `audit()`.
  Results distinguish absent settings, missing exchanges, no matching
  destination, possible destinations, and undetermined routing with reasons.
  Routing accounts for direct, topic, fanout, and decidable headers bindings,
  conditional alternate exchanges, and default-exchange queue routes. Terminal
  queues remain visible; streams are explicitly not applicable.
- `ClusterAuditor.queue_type_inventory()` groups captured queues by type across
  the cluster and per virtual host, with derived counts and retained queue
  identities. The immutable inventory is also included in `audit()`. Captured
  vhost defaults and empty vhosts survive graph serialization; missing defaults
  remain unknown and do not override existing queue types.
- A [RabbitMQ 4.3 complex-topology demo](tests/integration/topology_profiles/replay/4.3.8/README.md)
  with a full definitions export, queue/exchange runtime snapshots, and expected
  topology audit findings.

### Changed

- Raised the minimum HTTPX2 version to 2.16.0.
- Response models parse wire field names. Reload response dumps using Python
  field names with `by_name=True`.
- Response argument maps, policy definitions, and exported vhost limits expose
  their validated dictionaries through `.root`, retaining typed attributes.
  For Python-name construction, replace calls such as
  `ExportQueueArguments(dead_letter_exchange="dlx")` with
  `ExportQueueArguments.from_fields(dead_letter_exchange="dlx")`. Ordinary
  constructors and validation methods interpret literal wire keys.
- Message-loop candidate searches skip residual cyclic components that no
  longer contain a republishing hop, avoiding unnecessary enumeration without
  changing findings or cycle limits.

### Fixed

- Captured argument, policy, and vhost-limit maps preserve custom keys that
  resemble Python attribute names. Keys such as `dead_letter_exchange`,
  `alternate_exchange`, and `x_match` no longer create routing settings or
  rename headers; absent wire aliases are not invented during serialization.
- Shovel topology treats AMQP 1.0 v2 exchange addresses as destinations only.
  Empty AMQP 0-9-1/local source keys and legacy AMQP 1.0 destination keys are no
  longer reported as fixed empty routing keys.
- Cluster definitions accept explicit null global-parameter values while
  continuing to reject missing values.

## [0.4.0] - 2026-10-17

### Added
- `ClusterAuditor.competing_shovel_consumers()` identifies two or more shovels
  configured to consume from the same confirmed-local queue. Results preserve
  cluster and virtual-host identity, exclude known stream queues, and describe
  potential contention rather than active consumers or proven message loss.
  Immutable `CompetingShovelConsumers` results are also included in `audit()`.
- `ClusterAuditor.fanout_exchange_bindings()` returns each fanout exchange and
  its distinct, directly bound queues as immutable `FanoutExchangeBindings`
  and `FanoutQueue` values, also included in `audit()`. Results keep virtual
  hosts separate, deduplicate parallel bindings, and retain dangling queue
  identities. Quorum replication factors use captured queue membership,
  including the leader, and remain `None` when unavailable. Membership counts
  are retained on `QueueNode.replication_factor` for offline graph analysis;
  they are not physical disk-write estimates.

### Changed
- Replaced HTTPX with HTTPX2 as the HTTP backend. The concrete adapter is now
  `http_adapter.httpx2.Httpx2Adapter`, and custom transports use HTTPX2 types
  such as `httpx2.MockTransport`. HTTP client loggers are now named `httpx2` and
  `httpcore2.*`, and the default User-Agent is `python-httpx2/<version>`.
  Explicit SDK CA and mutual TLS configuration continues to use the supplied
  SSL context.

### Fixed
- TLS certificate-loading failures during client initialization raise
  `TransportError`, preserving the underlying SSL or file I/O exception.
- Shovel response serialization round trips preserve nested endpoints and their
  protocols with either alias setting.
- Quorum queue requests and responses use `x-quorum-initial-group-size` for
  `initial_cluster_size`, preserving the requested initial replication size.
- Cluster definitions parsing rejects error responses, empty objects,
  single-vhost exports, and incompatible export formats instead of treating
  them as empty cluster captures. Older exports without format metadata and
  valid empty definitions sections remain accepted.

## [0.3.0] - 2026-10-14

### Added
- Public `RabbitMQClient.close()` and context-manager support for deterministic
  connection cleanup, including cleanup after failed version discovery.

### Changed
- Binding creation returns raw virtual-host names and `properties_key` values,
  matching binding-list responses. Pass names and binding keys without URL
  pre-encoding; managers encode individual path segments.
- `HttpResponse.json()` accurately exposes an arbitrary decoded JSON value as
  `object`, rather than incorrectly annotating every response as a dictionary.
- Updated locked runtime and development dependencies to address reported
  advisories in AnyIO, IDNA, msgpack, pip, and urllib3.

### Fixed
- Definitions exports accept the `all-with-x` and `any-with-x` headers binding
  modes, preserving their arguments and parallel topology edges.
- Definitions parameters preserve component-specific JSON values, including
  cleared vhost limits and array-valued federation upstream sets.
- Queue declarations retain `x-queue-type` inside `arguments` in compatibility
  mode, preventing the virtual host default from silently changing the requested
  classic, quorum, or stream implementation.
- Exchange declarations send `auto_delete` using the broker's correct wire key;
  the former `auto-delete` spelling remains accepted during model validation.
- Resource names, administrative vhost arguments, and binding keys are encoded
  consistently, including URL delimiters, literal percent signs, UTF-8 names,
  and dot-only path segments.
- Malformed list and overview response containers raise SDK errors instead of
  leaking Python exceptions or silently becoming empty resource lists.
- Captured-file loading maps JSON decoder value and recursion failures to
  `TopologyLoadError`, preserving the underlying cause.
- CI explicitly selects each job's Python version and verifies matrix
  interpreters before running tests.
- Built wheels and source distributions include the Apache-2.0 license text.
- Basic authentication supports UTF-8 usernames/passwords and sends credentials
  even when the configured password is empty.
- Operations on a closed HTTP adapter raise `TransportError`.
- Message-loop candidate searches skip SCCs without an internal republishing
  hop, avoiding unnecessary structural-cycle enumeration.
- Retry backoff waits only between attempts, without delaying the final failure.

## [0.2.0] - 2026-08-08

### Added
- Dynamic shovel management through `RabbitMQClient.shovels`, including typed
  AMQP 0-9-1, AMQP 1.0, and local source/destination models and shovel status
  queries.
- Typed cluster-wide and virtual-host definitions exports through
  `AdminManager.export_definitions()` and `AdminManager.export_vhost_definitions()`.
- `ClusterAuditor` and immutable topology graph models for constructing and
  auditing captured RabbitMQ configuration. Analysis covers strongly connected
  components, structural cycles, message-loop candidates, dangling edges,
  reachability findings, and shovel endpoint/vhost findings.
- Policy-aware topology construction using broker-observed queue and exchange
  selections for dead-letter and alternate-exchange routes, without locally
  approximating RabbitMQ policy regular expressions.
- Paginated queue and exchange listing with page metadata, name filtering,
  regular-expression filtering, optional statistics suppression, and
  deterministic `list_all()`/`list_by_vhost()` conveniences.
- Typed regular and operator policy management through
  `RabbitMQClient.policies` and `RabbitMQClient.operator_policies`, including
  create/update, get, list, and delete operations. Known definition settings
  are typed while plugin-provided keys are preserved during validation and
  wire serialization.
- Pickle-compatible serialization for `ClusterTopology`. Derived lookup caches are
  rebuilt on deserialization so topology values can be transferred across
  spawned process boundaries and analyzed with `ClusterAuditor.from_topology()`.
- Top-level re-exports of request/response models and enums, so the public API
  can be imported directly from the package root (e.g.
  `from rabbitmq_management_sdk import QueueRequest`).
- `RabbitMQClient.version` property exposing the broker version detected at construction.
- A topology-specific `RabbitMQError` hierarchy covering loading, definitions
  validation, resource snapshots, graph translation, domain validation, and
  analysis requests.

### Changed
- Lowered the minimum supported Python version from 3.14 to **3.12**.
- Moved resource implementations from `rabbitmq_management_sdk.domains` to
  `rabbitmq_management_sdk.resources`.
- Removed redundant `V4` suffixes from manager class names; API-version routing
  remains the responsibility of `RabbitMQClient`.
- `admin.get_vhost_limits()` now returns `VhostLimitResponse | None`
  (previously `VhostLimitResponse`) and returns `None` when a vhost has no
  configured limits.

## [0.1.0] - 2026-06-07

### Added
- Initial release: a typed client for the RabbitMQ HTTP Management API covering
  queues, exchanges, bindings, virtual hosts, and limits—with automatic
  broker-version detection, Basic-Auth and mTLS support, an exponential-backoff
  retry transport, and a `RabbitMQError` exception hierarchy.

[Unreleased]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.11.0...HEAD
[0.11.0]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/brianmori/rabbitmq-management-sdk/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/brianmori/rabbitmq-management-sdk/releases/tag/v0.1.0
