# Capture and evidence contract

An offline audit answers questions about the configuration you supplied. For
example, a missing binding can mean a missing route, but it can also mean that
only the first page of bindings was saved. Schema validation cannot distinguish
those situations. Capture scope and provenance are part of interpreting results.

Use the SDK collector for a new broker capture or load existing response files
with the [auditor](topology-auditing.md#audit-from-files). The
[construction guide](topology-graph-construction.md) explains how the inputs
become graph evidence.

## Collect, save, and replay an audit capture

Install the SDK and set `RABBIT_HOST`, `RABBIT_USER`, and `RABBIT_PASS` in
your process environment. `RABBIT_PORT` defaults to `15672`. For TLS or
mutual TLS, see the [client configuration examples](../README.md#authentication).
Choose a new file path in an existing private directory.

```python
import os
from pathlib import Path

from pydantic import SecretStr

from rabbitmq_management_sdk import AuditCapture, Config, RabbitMQClient

config = Config(
    host=os.environ["RABBIT_HOST"],
    port=int(os.environ.get("RABBIT_PORT", "15672")),
    username=os.environ["RABBIT_USER"],
    password=SecretStr(os.environ["RABBIT_PASS"]),
)

with RabbitMQClient(config) as client:
    capture = client.collect_audit_capture()

path = Path("audit-capture.json")
capture.save(path)

saved = AuditCapture.load(path)
print(saved.manifest.cluster_id, saved.manifest.broker_version)
report = saved.to_auditor().audit(max_cycles=100)
print("Message-loop candidates:", len(report.message_loop_candidates.cycles))
```

`collect_audit_capture()` reads `GET /api/definitions`, every page of
`GET /api/queues`, then every page of `GET /api/exchanges`. It uses one
client connection configuration and ignores the client's default virtual host
for these cluster-wide requests. The listing queries send `page` and
`page_size`, leaving the broker's statistics behavior unchanged to retain
available observation fields. No name, column, or virtual-host filter is
applied. The default page size is 100 and the supported range is 1 through 500.
If necessary, pass
`in_cluster_amqp_hosts` and `cluster_label` to `to_auditor()` when
interpreting the capture.

The account needs permission to export cluster definitions and to list queues
and exchanges across the vhosts you want to audit. RabbitMQ can limit listing
visibility to vhosts the account has access to, including for users tagged
`administrator`. Verify access to the intended vhosts and direct the client to
an endpoint that serves a single cluster. The collector uses the same
configured endpoint for each request. Proxies and load balancers must supply
consistent routing. [RabbitMQ 4.3 management permissions](https://www.rabbitmq.com/docs/4.3/management#access-and-permissions)

Capture during a quiet window when possible. Topology changes and permission
changes can occur between requests or pages. The collector uses the same page
number, count, and duplicate-identity checks as whole-list manager reads and
raises `AuditCaptureError` when a listing fails validation. Equal counts can
still hide replacements or visibility gaps. A successful bundle
records the pages returned to that account during sequential reads. It
provides no atomic snapshot or verification of total cluster visibility.

### Supplement missing queue policies

In the [RabbitMQ 4.4.2 placement example](../tests/integration/quorum-configuration/4.4.2/README.md#member-placement-tag-replay),
the cluster listing omitted the selected policies. The queue declared `az`,
the regular policy specified `region`, and the operator policy specified
`rack`. The vhost listing supplied both policy names and the effective value
`rack`. Without those observations the audit reports the tag key as unknown.

To request this additional evidence, use the `config` from the example above.

```python
from rabbitmq_management_sdk import RabbitMQClient

with RabbitMQClient(config) as client:
    capture = client.collect_audit_capture(supplement_queue_policies=True)

for read in capture.manifest.queue_policy_reads or ():
    print(read.vhost, len(read.listing.pages))
    for source in read.supplemented:
        print(source.name, source.fields)

auditor = capture.to_auditor()
```

After the three cluster reads, the collector visits only observed vhosts
with a gap in `policy`, `operator_policy`, or `effective_policy_definition`.
It reads every page of `GET /api/queues/{vhost}` with `disable_stats=true`
and the same `page_size`. The account needs access to those listings.
There is one paginated listing per affected vhost, in vhost name order.
These sequential requests extend the capture window.

- An omitted field or empty selector name can be filled. An explicit null
  remains evidence, including a null selector meaning no selection. An
  effective definition is compared as a whole, including an empty map.
  If neither read supplies a field, the gap remains.
- Each vhost listing must match the cluster listing's queue names in that
  vhost. The collector checks queue type, durability, auto-delete, available
  exclusivity evidence and the full set of arguments retained by the queue
  response models. An added, removed or changed argument can indicate a queue
  was recreated between reads. An explicit null differs from an omitted key.
  Declaration or policy conflicts, changed queue sets, invalid pages and
  failed requests raise `AuditCaptureError`. Retry the entire capture during
  a quieter window. Replacement with an identical declaration can still go
  undetected.
- Only the three policy fields can be added. The original queue order,
  arguments and quorum membership come from the cluster read. Exchange
  observations and policy declarations are unchanged. Normal sanitization
  applies before saving. Replay uses the merged observations offline.

### Bundle format and publication

The JSON file contains `manifest`, `definitions`, `queues`, and
`exchanges`. The default collector continues to write the JSON integer `1`
for `manifest.schema_version`. Opting into queue policy reads writes version
`2`, which requires a reader that supports this feature. `AuditCapture.load()`
accepts both versions.

In version 2, `manifest.queue_policy_reads` records a raw vhost name,
`disable_stats`, the listing's logical endpoint, acquisition window and page
counters, and the queue names and fields supplied by that read. An empty
list means the cluster rows needed no extra reads. An empty `supplemented`
list on a read means it added no usable fields. Version 1 omits this manifest
field and the Python attribute is `None`.

Version 2 validates the read windows in acquisition order. Definitions come
first, then the cluster queue and exchange listings, followed by each
supplemental vhost listing in manifest order. Each read must finish at or
after its start. The next read may start at the same instant or later.
Collection and replay reject overlapping or reversed windows.

The manifest records the cluster-wide request paths,
the UTC start and finish of each endpoint read, the broker's cluster ID and
name when available, and the broker version and its source. The manifest
uses a version established by the definitions when available and can fall
back to the client's earlier overview request. Concrete permission checks
use the resolved definitions version or captured overview in replay. Queue
and quorum configuration analysis continues to use the definitions. A
client version override only selects client behavior.

Each listing's manifest records the requested page size and the broker's
reported page number, page count, page size, total count, filtered count,
and item count for each page. An empty listing still has a recorded first
response, which may report zero pages. The capture uses logical API paths
without the management host, headers, or client configuration.

The collector returns only after all reads and sanitization succeed.
`save()` writes to a private temporary file next to the destination and
publishes it as a single complete file. The destination must support hard
links and must be new. An interrupted process can leave a temporary file.
`load()` validates the bundle format version and paired page evidence and
reapplies sanitization. Collection and load both reject inconsistent provenance
with `AuditCaptureError` before returning a capture for replay.

- Definitions can supply one distinct nonempty `internal_cluster_id`. Repeated
  copies of the same ID are permitted. A nonempty manifest ID must match the
  definitions ID. Empty or absent IDs supply no identity evidence.
- `rabbitmq_version` and `rabbit_version` are direct broker version claims.
  If both have values, they must agree. When neither has a value, legacy
  `product_version` is used for `product_name: "RabbitMQ"` or an omitted
  product name. A different product name leaves `product_version` as
  branding metadata. RabbitMQ can override the displayed product version
  independently of the broker version.
  [4.2.9 version metadata](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit.erl#L1395-L1457),
  [4.3.8 version metadata](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit.erl#L1394-L1456).
- A manifest version attributed to the definitions must match their resolved
  version. Only [legacy version 1 manifests](#replay-legacy-branded-product-versions)
  can retain a matching branded product claim when definitions supply no
  broker version. Collection checks the captured overview against the resolved
  version when both exist. Loading also checks any overview claim in the
  manifest against the definitions. Disagreement raises `AuditCaptureError`.

These checks establish internal consistency. Authenticity requires independent
evidence.

Capture failures raise `AuditCaptureError`. Failed HTTP reads identify the path
and, when applicable, page and status without including broker response bodies.

#### Replay legacy branded product versions

The schema-1 collector in `48986b9` could copy a branded
`product_version` into the manifest's `broker_version` with source
`definitions`. When the definitions supply no broker version, loading
accepts that legacy claim only if it exactly matches the nonempty
`product_version` retained in the definitions. Saving the loaded bundle
preserves the recorded manifest and branding metadata.

The retained claim is product provenance. Concrete permission checks
report `broker_version_not_captured` when that is the only version claim,
even if the product version resembles a supported release such as
`4.3.8` or `4.4.2`. Newly collected branded captures use the broker version rules
above.

### Sanitization in the supported collector

The collector retains raw resource, vhost, policy, broker node, and cluster
identities for audit joins. It preserves presence for audit evidence, including
explicit nulls, empty arrays or maps, and omitted sections. It replaces
password hashes, removes descriptive vhost metadata and observation statistics,
and retains the global identity parameters and the runtime components used by
the audit. Grants and their patterns are retained for the permissions audit.

Collection and `AuditCapture.load()` both strip the
[quorum runtime statistics](resource-models.md#response-parsing) from queue
observations. These include priority counts, delayed-message counts and
timestamps, and the `delayed_retry` display string. Queue arguments, effective
policy definitions and quorum membership remain available for replay.

Shovel URIs keep the authority, vhost, and failover sequence needed by the
topology parser. Userinfo, unrelated query options, and malformed URI text
are removed. AMQP 1.0 retains the vhost from the `hostname` query option when
it resolves. Captured shovel addresses, queue names, exchange names, and
routing keys keep their literal strings. Malformed values in those fields are
saved as `null`. The bundle also retains supported shovel transfer settings,
including prefetch, reconnect delay, and consumer arguments. Recognized
credential values in extensible arguments, policy settings, and shovel
transfer settings are masked, with distinct replacements for distinct masked
binding values. See [sanitization code](../src/rabbitmq_management_sdk/client/_capture_sanitization.py)
for the retained components and recognized credential fields.

Stream observations and definitions retain the captured `x-stream-initial-offset`
key and value, including explicit zero, null, and unfamiliar values echoed by
older brokers. An omitted offset stays absent when saving and replaying the
bundle. Definitions retain literal custom argument keys and the original
`x-max-age` spelling. When two captures of the same queue contain different
offset declarations, `compare_captures()` reports `arguments` as a changed
queue attribute. Normalized stream configuration keeps integer and null
evidence from both sources for topology-only replay. The same applies to
`x-stream-max-segment-size-bytes`. The `stream_configuration_evidence`
comparison also detects changes confined to queue observations, including a
disagreement with an unchanged declaration. It works with existing bundles.
[Stream offset evidence](queue-limits.md#read-captured-stream-initial-offsets) · [Compare stream configuration evidence](capture-comparison.md#compare-stream-configuration-evidence)

For RabbitMQ 4.4 quorum member placement, retain `x-member-placement-tag` in
queue arguments and `member-placement-tag` in regular and operator policy
definitions. Queue observations can supply the selected policy names and
`effective_policy_definition`. If the cluster endpoint omits these fields,
[supplement missing queue policies](#supplement-missing-queue-policies) during collection.
A captured argument alone cannot establish support, since older brokers can
echo unfamiliar queue arguments. [4.4.2 replay provenance](../tests/integration/quorum-configuration/4.4.2/README.md#member-placement-tag-replay)

If captured separately, provide the broker's `quorum_queue_member_placement_tag`
application setting as `QuorumPlacementDefault` when building the auditor.
Supply this setting and node tags alongside the bundle. Pass node-tag
observations from the same time window to the resilience audit.
Placement evidence masks credential-like tag keys and node-tag values.
Redaction placeholders cannot establish a placement key or a shared domain.
Identify synthetic node tags as such when demonstrating modeled domain loss.
[Offline placement example](quorum-resilience.md#group-members-by-the-configured-placement-tag)

Treat the sanitized bundle as internal evidence. Deployment names, grants,
patterns, and custom payloads can be sensitive, and application-specific
secrets can be stored under arbitrary names. Review any bundle before sharing
it outside its intended audience. Use a separate importable definitions export
for broker backup and restore.

## Collect compatible inputs

| Input | Required shape and scope | What it establishes |
| --- | --- | --- |
| Definitions | Cluster-wide `ClusterDefinitionsResponse` / `admin.export_definitions()` | Declarations, routing configuration, policies and runtime parameters, user names and management tags, ordinary and topic permissions, vhost count caps, available version and cluster metadata |
| Queue observations | Complete queue array, with every page collected | Observed types and exclusivity, regular/operator policy selection, effective policy definition, and available quorum members, leader, and online members |
| Exchange observations | Complete exchange array from the same broker/window | Selected policies when reported, exchanges omitted from definitions, and target presence for declared policy references |
| Local host mapping | Caller-supplied `in_cluster_amqp_hosts` | Which hosted shovel endpoint candidates belong to this cluster |
| Failure-domain mapping | Optional `failure_domains` on the resilience or aggregate audit | Caller-defined broker assignments for failure scenarios |
| Quorum placement tag observations | Optional `node_tags` on the resilience or aggregate audit | Exact broker and usable tag key and value, independent of caller-defined scenario domains |
| Broker quorum placement fallback | Optional `quorum_placement_default` on auditor construction or replay | Separately captured RabbitMQ 4.4 application setting, including established absence |

Supply queue and exchange observations together or omit both. The public facade
requires the pair; policy-dependent routes may require it even when quorum
membership is irrelevant. A single-vhost definitions export has a different
shape and cannot replace the cluster-wide input. Do not widen a failed scoped
request into a cluster-wide request as an implicit workaround.

For manually assembled inputs, use the managers' complete `list_all` conveniences, or collect
and flatten every page yourself before file loading. An empty successful array
is different from a failed request, a page object, or a truncated JSON document.
Do not recover capture failures by substituting `{}` or `[]`.

Capture all inputs in one broker/window, preferably while configuration is
quiescent. Sequential HTTP calls are not an atomic snapshot. Account permissions,
filters, pagination, and concurrent changes can limit what was observed. The
SDK validates shapes and selected consistency rules, not those capture claims.

RabbitMQ 4.4.2 omits bindings to exclusive queues and bindings whose destination
queue no longer exists when the exporter checks it. An omitted binding supplies
no topology edge. The SDK preserves dangling binding records present in a capture.
[4.4.2 binding export source](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_definitions.erl#L1164-L1174)
Disabling statistics does not remove the need for complete resource lists.

Filtered observations still need the fields required by their response schemas.
Check [QueueResponse](../src/rabbitmq_management_sdk/resources/v4/queues/schemas/queue_response.py)
and [ExchangeResponse](../src/rabbitmq_management_sdk/resources/v4/exchanges/schemas/exchange_response.py)
before selecting columns. A field present in raw JSON is not necessarily retained
by the schema or graph. For quorum resilience, include `members`, `leader`,
and `online` to retain the available placement evidence. See the
[quorum resilience guide](quorum-resilience.md#capture-and-interpret-the-evidence).

Include `exclusive` to assess non-durable classic queue declarations against
RabbitMQ 4.3 defaults. The observation must match a declared queue's identity,
type and durability. The definitions export omits exclusive queues, so even
paired observations do not make the declared-queue check an inventory of
temporary queues. [Declaration compatibility](declaration-compatibility.md).

## Preserve the meaning of missing evidence

| Captured state | Interpretation |
| --- | --- |
| A definitions section is omitted | Some schema collections default to empty; successful parsing does not prove that section was captured or empty on the broker. |
| A section is explicitly `[]` | The capture contains an empty list; completeness still depends on acquisition scope. |
| The `bindings` section is omitted | Ordinary exchange routing has an open branch because matching bindings may be missing. An explicit `bindings: []` records zero captured bindings. A contained default exchange still routes implicitly by queue name. |
| The `queues` section is omitted | The vhost capacity comparison leaves the declaration count and queue-limit difference unavailable. The quorum resilience comparison leaves declaration absence unresolved. An unmatched default-exchange key in a publication reachability result also remains unresolved. An explicit `queues: []` can establish zero captured declarations for a represented vhost in scope. |
| `permissions` or `topic_permissions` is omitted | That declaration section and its exposure counts are unavailable. An explicit empty list instead supplies a section with no captured grants and zero counts. |
| A matching vhost limit runtime parameter has `value: []` | Both caps are explicitly empty in that parameter. A missing `parameters` section does not establish this. A supplied embedded vhost limit object can provide fallback evidence. |
| A recognized argument-map key is omitted | No value for that key was captured. Policy/default resolution may still be needed. |
| An exchange's entire argument map is omitted | A matching observation can supply the map. If both maps are unavailable, the capture cannot rule out a direct alternate. An explicit `arguments: {}` captures a map with no direct alternate. |
| A binding's argument map is omitted | Headers matching remains unresolved. The [topic binding audit](exchange-routing-coverage.md#find-redundant-literal-topic-bindings) requires an explicit `arguments: {}`. |
| An argument-map key is explicitly `null` | Preserve the null. Quorum configuration records it as uncertain evidence rather than silently substituting a default. |
| Observed `policy` or `operator_policy` is explicitly `null` | An explicit null records no selection for that policy kind. An omitted selector can leave quorum, policy inventory, dead-letter, and alternate-exchange evidence uncertain. |
| Observed `policy` or `operator_policy` is an empty string | The selector is unavailable, with the same uncertainty as an omitted selector. |
| The `policies` section is omitted | The capture can leave a policy-derived DLX or alternate exchange unknown when direct settings and observations do not settle the route. An explicit `policies: []` records an empty list. |
| The exchange listing is omitted or the saved manifest shows filtering | Matching exchange evidence can confirm a policy target. An unmatched target remains undetermined because definitions can omit internal exchanges. |
| `effective_policy_definition` is `{}` versus `null` | An empty definition is a captured map; null does not establish an empty effective definition. Conflicts with other evidence remain uncertain. |
| `members` is missing or empty | Quorum replication factor is unknown (`None`), not zero or the configured initial group size. |
| `online` is omitted or null versus `[]` | Omission or null leaves online evidence unknown. An empty list reports zero online members. |
| `leader` is omitted, null, or empty | The reported leader identity is unknown. |
| `exclusive` is omitted or null | Exclusivity is unknown. An explicit `false` establishes a non-exclusive queue when the observation agrees with the declaration. |
| Broker version is omitted or unsupported by the resolver | Quorum effective configuration remains unknown; a client version override does not fill capture metadata. |
| Queue argument map or policy sections are omitted | The limits audit leaves affected settings unknown unless other captured evidence resolves them. |
| A quorum observation omits `x-message-ttl` or `x-expires` | Earlier serializers dropped these fields. If the definitions argument map was also omitted, the corresponding limit remains unknown. Replay can recover values from raw observations that still contain them. |
| A current stream policy reports `stream-max-segment-size-bytes` | The stream retention audit preserves the policy value as evidence. The applied setting requires creation-time or runtime configuration evidence. |
| A stream observation omits `x-stream-initial-offset` | The observed input is `unset`. An unavailable matching observation gives `observations_not_captured`, and an explicit null gives `captured_null`. This input evidence is retained independently of version applicability. |
| Dynamic shovel `ack-mode` is omitted versus explicitly null | Omission can use the documented default for a captured 4.2, 4.3, or 4.4 version and supported protocols. Explicit null is invalid evidence. |

These are field-specific meanings, not a universal null convention. Inspect the
consumer of each field. The quorum resolver checks Pydantic field presence;
other response fields and collections can have defaults that hide omission if
you look only at their values.

Keep original wire keys and explicit nulls in response argument maps. When
serializing validated responses, use wire names and preserve omitted fields
where relevant (`by_alias=True`, `exclude_unset=True`); do not use
`exclude_none=True` for evidence retention. Such a dump is still not a lossless
archive of raw JSON: unknown model fields may already have been ignored. See
[resource-model serialization](resource-models.md#constructing-and-serializing-argument-maps).

`ConfigurationValue` distinguishes `known`, `unset`, `unknown`, and
`not_applicable`. A finding without a value is not automatically disabled or
compliant. The [quorum audit guide](quorum-queue-auditing.md#values-and-evidence)
defines the current result contract and setting-specific policy resolution.
The [quorum delivery comparison](capture-comparison.md#compare-quorum-delivery-configuration)
uses this retained evidence for saved captures and topology-only replay.
See [queue limits and retention](queue-limits.md#read-capture-evidence) for
the field presence and effective policy evidence used by the limits audit.
See the [vhost permissions and limits inventory](vhost-permissions.md) for
cluster definitions evidence for vhost-level queue and connection caps.
The [vhost capacity comparison](capture-comparison.md#compare-vhost-limits-and-captured-queue-counts)
uses the existing bundle's queue section presence and retains limit evidence
even when the declaration count is unavailable. Topology-only replay without
definitions preserves limits and leaves the count unavailable.
The [quorum resilience comparison](capture-comparison.md#compare-quorum-resilience-across-captures)
uses the same retained member, leader, and online observations for saved
bundles and topology-only replay. Queue additions, removals, and type changes
require captured declaration evidence on both sides.
The [principal lookup](vhost-permissions.md#look-up-a-principal-across-vhosts)
uses tags and grants from the existing bundle and tracks presence for each
of the three sections independently. The
[permission exposure summary](vhost-permissions.md#summarize-captured-permission-exposure)
uses the same retained evidence. Counts reflect the scope of the capture.
The [exposure comparison](capture-comparison.md#compare-exposure-fields-and-management-tags)
uses the shared vhost scope for grant counts and deltas. It compares tag
membership at cluster scope when both captures supply known tags.
The [grant comparison](capture-comparison.md#compare-ordinary-and-topic-permission-declarations)
uses those same independent grant flags to establish additions and removals
within the shared scope.
The [concrete permission checks](vhost-permissions.md#explain-concrete-amqp-permission-checks)
retain the resolved broker version or a saved bundle's captured overview for
trusted topology transfer. Standalone definitions with conflicting broker
version fields leave operation results undetermined. The topology also
retains exchange declarations and exact exchange type and internal flags
from positive observations. The broker's
definitions export omits the exchange `internal` field and excludes most
internal exchanges. Supply matching exchange observations for direct publish
questions that need this evidence. Absent resource declarations or
observations leave existence unresolved for a named exchange, even when
a binding makes that exchange appear in the routing graph.
[4.2.9 exchange export](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_definitions.erl#L1091-L1114),
[4.3.8 exchange export](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_definitions.erl#L1122-L1145).

For [publication reachability](exchange-routing-coverage.md#explain-which-queues-a-publication-can-reach),
the topology retains alternate-policy and argument gaps for named
exchanges found only in observations. Saved bundle replay and trusted
transfer can therefore evaluate an unreferenced observed origin while
keeping the graph's node set. Conflicting declaration and observation
types leave a visited branch unresolved.

See [reverse policy lookup](policy-inventory.md) for resource-level selection
evidence and the limits of standard exchange observations.

## Record provenance alongside fixtures

For a new broker-derived fixture bundle, document:

- exact broker version and image digest where available, enabled plugins and
  relevant broker configuration;
- capture date/window, endpoint/query parameters, pagination completion, and
  permissions or scope restrictions;
- whether the data is a full cluster capture, a sanitized capture, or a
  deliberately scoped projection for one test;
- which fields were removed or renamed, and how identities remain consistent
  across definitions, observations, endpoints, and expected results;
- the reproducible scenario, expected findings, test files, and deliberate
  regeneration command;
- what the fixture establishes: declaration acceptance/read-back, configured
  routing, or separately observed runtime behavior.

Use a bundle README and, when useful, a provenance sidecar with artifact hashes.
For manually assembled inputs, `ClusterAuditor.from_files()` reads only the
supplied response files. A projection of an
isolated test vhost must not be described as evidence of full-cluster coverage.
One-node captures cannot demonstrate tolerance of failures across broker nodes.

## Sanitize without changing the scenario

Definitions can contain password hashes, users and grants, internal identifiers,
and credentials in shovel/federation URIs. Keep original operational captures
outside version control and sanitize a separate copy:

1. Remove credential material and unrelated sensitive sections. User/grant data
   needed for a test should be synthetic and described as such.
2. Rebuild credential-free URI values; inspect query parameters as well as
   userinfo for secrets. Do not print raw URIs or failure messages during review.
3. Replace sensitive resource, cluster, member, and host identifiers consistently
   across the bundle. Preserve distinctions that affect routing or locality.
4. Preserve relevant argument keys, nulls, policy selections, failover lists,
   and protocol semantics. Sanitization must not manufacture a healthier graph.
5. Review the resulting files and replay the expected results against them.

The [4.3 complex-topology demo](../tests/integration/topology_profiles/replay/4.3.8/README.md)
uses a sanitized export from a disposable broker. Its documented import
projects the topology onto the disposable broker's existing user accounts.

The [4.3.8 quorum configuration bundle](../tests/integration/quorum-configuration/4.3.8/README.md)
and [4.4.2 evidence guide](../tests/integration/quorum-configuration/4.4.2/README.md)
document scoped projections and sanitized identities. The quorum fixtures
record configuration acceptance and read-back.
Keep each bundle's stated scope and exceptions when reusing its evidence.

## Regenerate deliberately and verify the boundary

The [cross-version topology profiles](../tests/integration/topology_profiles/README.md)
store definitions, queues, and exchanges as standalone JSON for RabbitMQ
4.2.9, 4.3.8, and 4.4.2. The repository's replay tools combine those files
with the stored manifest to verify the original bundle hash and exercise the
saved-bundle API. A separate provenance file records the broker image,
enabled plugins, and live probe results. The 4.3.8 seed and historical
captures retain their original bytes. The 4.3.9 live pin is validated separately.

The three-node quorum profiles record a separate capture window for each
side of a graceful application stop. The before and after observations retain
the same queue members and the reported change in leader and online members.
Default cluster names can differ when the collector switches to a surviving
broker. The live probe identifies the stopped broker and the two delivered
payloads in the 4.4.2 provenance.
[Quorum failover evidence](quorum-resilience.md#verification)

Ordinary tests should replay checked-in evidence, not regenerate it. Follow the
bundle's explicit recapture procedure against a disposable broker, review the
new version and sanitization, and update expected results only when the broker
evidence justifies them. Do not overwrite captures as a side effect of an audit.

Use public `ClusterAuditor` entry points for capture integration tests and the
split parser/model suites for focused translation invariants. Check missing
values, invalid containers, and contradictory observations as well as successful
findings. File/JSON/schema failures through the facade must remain SDK exceptions
with causes preserved; see [loading errors](topology-auditing.md#diagnose-loading-and-analysis-errors).

The stored graph cannot recreate omitted definitions, credentials, statistics,
or provenance. `from_topology()` preserves retained graph evidence but does not
establish its origin or completeness. Pickles are for trusted compatible-version
process transfer, not untrusted input or a durable capture format.

When you have two saved inputs from the same broker, use
[`compare_captures()`](capture-comparison.md) to review declaration, binding,
and grant changes, observed policy selections, and contract outcomes.
