# Permissions and vhost limits inventories

Use `ClusterAuditor.vhost_permissions_inventory()` on RabbitMQ 4.2 or 4.3
cluster definitions to see which ordinary and topic permissions were captured
for each vhost and its configured queue and connection caps. The same inventory
is available on `auditor.audit().vhost_permissions_inventory`.

Use `ClusterAuditor.principal_lookup(name)` to review one principal's captured
grants across vhosts.

Use [concrete AMQP permission checks](#explain-concrete-amqp-permission-checks)
to evaluate an explicit example against the captured grants.

## Read the declarations for one vhost

Run this example with the SDK installed. It uses a small in-memory capture, so
it needs no broker. To read a saved cluster export, construct the auditor with
`ClusterAuditor.from_files(path)`.

```python
from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ClusterDefinitionsResponse,
)

definitions = ClusterDefinitionsResponse.model_validate({
    "rabbitmq_version": "4.3.6",
    "vhosts": [{"name": "/payments"}],
    "permissions": [{
        "vhost": "/payments",
        "user": "payments-api",
        "configure": "^$",
        "write": r"^payments\.in$",
        "read": "^$",
    }],
    "topic_permissions": [{
        "vhost": "/payments",
        "user": "payments-api",
        "exchange": "payments.in",
        "write": r"^payments\.created$",
        "read": "^$",
    }],
    "parameters": [{
        "vhost": "/payments",
        "component": "vhost-limits",
        "name": "limits",
        "value": {"max-queues": 200, "max-connections": 80},
    }],
})

inventory = ClusterAuditor(definitions).vhost_permissions_inventory()
payments = next(row for row in inventory.vhosts if row.vhost == "/payments")
for grant in payments.permissions or ():
    print("Ordinary", grant.principal, grant.write_pattern)
for grant in payments.topic_permissions or ():
    print("Topic", grant.principal, grant.exchange, grant.write_pattern)
print("Queues", payments.max_queues.status, payments.max_queues.value)
print("Connections", payments.max_connections.status, payments.max_connections.value)
```

```text
Ordinary payments-api ^payments\.in$
Topic payments-api payments.in ^payments\.created$
Queues capped 200
Connections capped 80
```

`VhostPermissionsInventory.vhosts` is ordered by exact vhost name and
includes declared vhosts with no routing resources. Ordinary grants are
ordered by principal, configure, write, and read patterns. Topic grants
are ordered by principal, exchange, write and read patterns. Principals
with the same name in different vhosts stay in separate rows. Patterns
are preserved as text. The inventory describes captured declarations.
Effective authorization and organizational policy are outside its scope.

## Interpret the capture evidence

Each permissions section has independent presence. A vhost row has
`permissions=None` or `topic_permissions=None` when that section was
omitted, and an empty tuple when the section was supplied with no entries
for that vhost. The inventory's `permissions_captured` and
`topic_permissions_captured` flags also preserve this difference when
there are no vhost rows. [Capture contract](capture-contract.md).

The caps are counts of queues and streams or concurrent client connections
within a vhost. The matching cluster definitions parameter has
`component="vhost-limits"` and `name="limits"`. RabbitMQ reads this parameter
when enforcing the caps. If the capture has no matching parameter, the
inventory can use the `limits` object embedded in a cluster vhost record.
The normalized row retains only the two known limit keys' meanings and
integer values. [RabbitMQ 4.2 vhost limits](https://www.rabbitmq.com/docs/4.2/vhosts#limits),
[4.2.9 broker lookup](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_vhost_limit.erl#L173-L186),
[4.3.6 broker lookup](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.6/deps/rabbit/src/rabbit_vhost_limit.erl#L173-L186).

| Captured evidence | Status | Retained value and meaning |
| --- | --- | --- |
| Positive integer | `capped` | The captured count is the configured maximum. |
| Zero | `blocked` | The captured value is `0`. The vhost cap blocks new queue declarations or client connections, depending on the setting. |
| Negative integer | `unlimited` | The original negative value is preserved. RabbitMQ interprets it as no cap for this setting. |
| Matching runtime parameter with an empty list or object | `cleared` | Both limits have no value in this explicit empty definition. |
| A key absent from a nonempty limit object, an empty embedded object, or a supplied parameters section with no matching record or embedded object | `unset` | No value for that cap was declared in the available evidence. |
| Missing parameters and embedded evidence, malformed limit values, or conflicting matching records for a key | `unavailable` | A count for this setting cannot be established. |

The status concerns the captured per-vhost cap. Other broker limits,
current usage, and later changes require separate evidence. The
[`queue_limits()` audit](queue-limits.md) addresses individual queue settings.
The [vhost capacity comparison](capture-comparison.md#compare-vhost-limits-and-captured-queue-counts)
shows changes to these caps and the distinct captured queue counts across two captures.

Trusted graph transfer preserves the projected inventory for
`ClusterAuditor.from_topology()`. A hand-built graph without permission or
limit metadata has unavailable evidence for its known vhosts.
[Sanitized capture fixtures](../tests/integration/vhost-permissions/README.md).

## Look up a principal across vhosts

Run this example with the SDK installed. It uses in-memory definitions and
needs no broker. For a saved bundle, load it with `AuditCapture.load(path)`
and get the auditor with `capture.to_auditor()`.

```python
from rabbitmq_management_sdk import ClusterAuditor
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ClusterDefinitionsResponse,
)

definitions = ClusterDefinitionsResponse.model_validate({
    "users": [{
        "name": "payments-api",
        "tags": ["management"],
        "password_hash": "[redacted]",
        "hashing_algorithm": "rabbit_password_hashing_sha256",
    }],
    "permissions": [
        {"user": "payments-api", "vhost": "/staging", "configure": "^$", "write": ".*", "read": "^$"},
        {"user": "payments-api", "vhost": "/payments", "configure": "^$", "write": r"^payments\.in$", "read": ""},
    ],
    "topic_permissions": [
        {"user": "payments-api", "vhost": "/payments", "exchange": "events", "write": r"^paid\.", "read": ".*"},
        {"user": "payments-api", "vhost": "/payments", "exchange": "archive", "write": "^$", "read": r"^paid\."},
    ],
})

auditor = ClusterAuditor(definitions)
principal = auditor.principal_lookup("payments-api")
assert principal is not None
print("Management tags", principal.tags)

if principal.permissions is None:
    print("Ordinary grants unavailable")
else:
    for vhost, grant in principal.permissions:
        print(vhost, grant.configure_pattern, grant.write_pattern, repr(grant.read_pattern))
        if grant.write_is_wildcard:
            print("The ordinary write pattern is literally .*")

if principal.topic_permissions is None:
    print("Topic grants unavailable")
else:
    for vhost, grant in principal.topic_permissions:
        print(vhost, grant.exchange, grant.write_pattern, grant.read_pattern)

inventory = auditor.audit().principal_permissions_inventory
assert inventory == auditor.principal_permissions_inventory()
assert inventory.by_principal["payments-api"] == principal
```

`PrincipalPermissionsInventory.principals` contains one row per exact name
seen in `users`, `permissions`, or `topic_permissions`, ordered by name.
`principal_lookup()` returns `None` if the name is absent from all three.
`users_captured`, `permissions_captured`, and `topic_permissions_captured`
each record whether the corresponding section was supplied, including when
the inventory has no rows.

| Row field | Evidence |
| --- | --- |
| `tags` | Management tags in string order. `()` means the user was declared without tags. `None` means a user declaration is unavailable or duplicate declarations disagree about tags. Grant-only principals still have rows. |
| `permissions` | `(vhost, VhostPermission)` pairs, ordered by vhost and configure, write, and read patterns. `None` means the section was omitted. `()` means zero captured grants for the principal. |
| `topic_permissions` | `(vhost, VhostTopicPermission)` pairs, ordered by vhost, exchange, and write and read patterns. It uses the same `None` and `()` distinction independently. |

The grant records preserve patterns verbatim. `configure_is_wildcard`,
`write_is_wildcard`, and `read_is_wildcard` on ordinary grants each compare
one field to the exact string `.*`. Topic grants expose the same checks
for write and read. The inventory describes captured declarations. Effective
authorization requires separate evidence.

The graph retains names and tags from user records. It excludes user hashes,
credentials, and raw user records. Saved capture replay and
`ClusterAuditor.from_topology()` expose the same inventory from the retained
evidence.

## Review grant changes between captures

Use `before.compare(after)` or `compare_captures(before, after)` to review an
ordinary grant's configure, write, and read patterns or a topic grant's write
and read patterns over time. The report has separate `permissions` and
`topic_permissions` fields. Check each field's evidence before interpreting
an empty list of changes. A captured empty section can establish a removal
within the shared vhost scope. An omitted section leaves that category
indeterminate. [Offline example with synthetic grants](capture-comparison.md#compare-ordinary-and-topic-permission-declarations).

## Summarize captured permission exposure

The saved RabbitMQ 4.2.9 definitions contain an ordinary grant for `observer`
in `/topic` and a topic grant for the empty exchange name in that vhost. Five
fields contain the literal pattern `.*`. Run this example from the repository
root with the SDK installed. It reads the saved definitions without a broker.

```python
from pathlib import Path

from rabbitmq_management_sdk import ClusterAuditor

path = Path("tests/integration/vhost-permissions/rmq-4.2.9.json")
auditor = ClusterAuditor.from_files(path)
report = auditor.permission_exposure()
observer = report.by_principal["observer"]
assert report == auditor.audit().permission_exposure

print("Principal", observer.principal)
print("Captured ordinary grants", observer.captured_ordinary_grant_count, observer.ordinary_vhosts)
print("Captured topic grants", observer.captured_topic_grant_count, observer.topic_exchanges)
for fields in (observer.ordinary_wildcard_fields, observer.topic_wildcard_fields):
    for item in fields or ():
        identity = item.identity
        pattern = getattr(item.declaration, f"{item.field}_pattern")
        print(identity.kind, identity.vhost, repr(identity.exchange), item.field, pattern)
for section, captured in (
    ("users", report.users_captured),
    ("permissions", report.permissions_captured),
    ("topic_permissions", report.topic_permissions_captured),
):
    if not captured:
        print("Gap", section, "section omitted")
for conflict in observer.conflicts:
    print("Gap conflicting declarations", conflict.identity, conflict.candidates)
```

```text
Principal observer
Captured ordinary grants 1 ('/topic',)
Captured topic grants 1 (('/topic', ''),)
ordinary /topic None configure .*
ordinary /topic None write .*
ordinary /topic None read .*
topic /topic '' write .*
topic /topic '' read .*
Gap users section omitted
```

`PermissionExposureReport.principals` includes every exact name found in the
three captured sections. Rows are in name order and `by_principal` is a
read-only exact-name lookup. `tags` comes from the user declaration. `()`
records an explicitly untagged user and `None` records unavailable or
conflicting tag evidence. Names and tags have no effect on grant analysis.

The ordinary scope contains distinct vhost names. The topic scope contains
distinct `(vhost, exchange)` pairs. `CapturedPermissionId` retains the cluster
ID when available, the vhost, the principal and, for a topic grant, the exact
exchange name. `PermissionWildcardField` carries this identity, the field
name, and the source declaration with its literal patterns. `^.*$` and `.*`
are distinct strings. The pattern text alone cannot establish which operations
would succeed.

The scope and wildcard counts describe captured evidence. Each grant identity
counts once, including when declarations conflict. Identical declarations
collapse in this summary. For a conflicting identity, `conflicts` holds each
distinct candidate declaration and its candidate wildcard fields. The
confirmed wildcard collections and counts use identities with one distinct
declaration. Ordinary scope and evidence are in vhost order, and topic scope
and evidence are in vhost and exchange order. Fields within a declaration
are in configure, write, and read order as applicable. Conflicts list
ordinary grants before topic grants, use the same identity order within each
kind, and list candidates in pattern order.

Each grant section is independent. An omitted section leaves its scope,
wildcard fields, and counts `None`. A supplied section with no entries for a
principal gives empty tuples and zero counts. Report-level presence flags
retain this distinction even with no principal rows. Saved bundles replayed
with `AuditCapture.load(path).to_auditor()` and auditors built with
`ClusterAuditor.from_topology()` use the same retained evidence. See the
[capture contract](capture-contract.md#preserve-the-meaning-of-missing-evidence).

For changes across captures, use `before.compare(after).permission_exposure`
to review grant identities, field transitions, and cluster-level tag
membership evidence by principal. The guide shows an application applying
its own expectations to a computed result.
[Exposure comparison example](capture-comparison.md#compare-exposure-fields-and-management-tags).
## Explain concrete AMQP permission checks

Publishing `payments.refunded` to the topic exchange `events` in
`/payments` needs ordinary write on the exchange name and topic write on
the routing key when a matching topic grant exists. This example uses
synthetic definitions and runs offline with the SDK installed.

```python
from rabbitmq_management_sdk import ClusterAuditor, compare_captures
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ClusterDefinitionsResponse,
)
from rabbitmq_management_sdk.topology import (
    PermissionOperationBatch,
    PermissionOperationQuestion,
)

payload = {
    "rabbitmq_version": "4.3.8",
    "vhosts": [{"name": "/payments"}],
    "exchanges": [{
        "name": "events", "vhost": "/payments", "type": "topic",
        "durable": True, "auto_delete": False, "internal": False,
    }],
    "permissions": [{
        "user": "payments-api", "vhost": "/payments",
        "configure": "", "write": "^events$", "read": "",
    }],
}
with_topic_grant = ClusterAuditor(ClusterDefinitionsResponse.model_validate({
    **payload,
    "topic_permissions": [{
        "user": "payments-api", "vhost": "/payments", "exchange": "events",
        "write": r"^payments\.created$", "read": "",
    }],
}))
without_topic_grant = ClusterAuditor(ClusterDefinitionsResponse.model_validate({
    **payload, "topic_permissions": [],
}))
topic_section_missing = ClusterAuditor(ClusterDefinitionsResponse.model_validate(payload))
batch = PermissionOperationBatch(
    protocol="amqp091",
    authorization_backend="rabbit_auth_backend_internal",
    questions=(PermissionOperationQuestion(
        principal="payments-api", vhost="/payments", operation="basic.publish",
        exchange="events", routing_key="payments.refunded",
    ),),
)

(result,) = with_topic_grant.explain_permission_operations(batch, vhosts={"/payments"})
for check in result.checks:
    print(check.source.kind, check.field, check.pattern, check.subject, check.status)

options = {"cluster_id": "payments-broker", "permission_operations": batch}
(change,) = with_topic_grant.compare(without_topic_grant, **options).permission_operations
(unknown,) = compare_captures(with_topic_grant, topic_section_missing, **options).permission_operations
print(change.before.status, change.after.status, change.changed)
print(unknown.after.status, unknown.after.gaps[0], unknown.changed)
```

```text
ordinary write ^events$ events match
topic write ^payments\.created$ payments.refunded no_match
fail pass True
undetermined topic_permissions_not_captured None
```

Each batch holds up to 100 questions and assumes the named principal has
already authenticated on a channel whose sole authorization backend is
`rabbit_auth_backend_internal`. A batch also attests that every supplied
permission section is complete for the declared vhosts in scope. For a
standalone projection, supply `vhosts` with its complete vhost names.
The default scope covers all declared vhosts in the capture. User records
and management tags are independent evidence and play no part in the
checks. The result describes modeled checks under these assumptions.
Authentication, live command success, channel permission caches, routing,
and delivery require separate evidence.

| Command | Ordinary checks | Additional topic check |
| --- | --- | --- |
| `basic.publish` | Write on the exchange. The default exchange identity is `""` and its permission subject is `amq.default`. | Write on the effective routing key for a topic exchange. The example assumes a single key and no extra keys from `CC` or `BCC` headers. |
| `basic.consume` | Read on the exact named queue. | None. |
| `queue.bind` | Write on the destination queue and read on the source exchange. | Read on the binding key when the source exchange is a topic exchange. |

The supported captured versions are **RabbitMQ 4.2.0 through 4.2.9**,
**4.3.0 through 4.3.9**, and **4.4.0 through 4.4.2**, inclusive. Use the plain `major.minor.patch`
release version. Later patches, other release series, and versions with
prerelease or build suffixes leave the result `undetermined` with
`unsupported_broker_version`.
[Source review and live test coverage](#broker-source-references).
[RabbitMQ access control guide](https://www.rabbitmq.com/docs/access-control).

Each answer retains the question, assumed backend and protocol, captured
versions, separate resource and applicability evidence, and checks in
command order. Each check exposes the exact grant identity, resource kind,
field, original pattern for a single candidate, subject, status, and gaps.
Identical grants collapse. Distinct candidates remain in canonical order
and leave that check undetermined. The explanation redacts credential-like
text in every candidate field, including anchored Basic and Bearer literals.
`opaque_pattern` applies only to a check that uses an affected field.
Raw grant inventories and the `permissions` and `topic_permissions`
comparison fields retain the captured text. A check with `no_additional_topic_grant`
has no pattern to match and contributes no restriction. A complete
ordinary grant section without a grant for the exact identity yields
`no_ordinary_grant`.
Omission of either section leaves its own checks undetermined.

The pattern subset is the exact string `.*`, the empty string (which the
backend treats as `^$`), and `^…$` around literal printable ASCII text
with dots escaped as `\.`. Other regex metacharacters and substitutions
are unsupported. Patterns are limited to 512 characters for matching and
subjects to 255 printable ASCII characters. The empty key `""` is a
supplied subject and can match an empty pattern. `None` means the key
is missing. The SDK checks these forms by literal comparison and leaves
other expressions and contexts undetermined.

A required check that fails settles the modeled conjunction even if
another check has a gap. A pass requires an applicable example and
determined, passing checks. Resource existence uses declarations and
positive exchange observations. A routing node synthesized from a reference
to a named predeclared exchange supplies no permission evidence. The
default exchange follows from its declared vhost.

A publish needs the exchange's internal flag to establish applicability.
The pinned definitions exporters omit that flag, and a matching exchange
observation can supply it. For a known direct, fanout, or headers
exchange, an unknown internal flag gives an applicability gap while the
exchange type establishes that no topic check applies. A publish on a
topic exchange needs a known non-internal flag to reach the topic check.
Publishing to an internal exchange and binding to the default exchange
are reported as inapplicable. Earlier ordinary checks retain their
results.

An exact printable UTF-8 resource name can be a valid command identity
while falling outside the ASCII permission matcher. For example, with
topic read and write set to `^ok$` on the non-internal topic exchange
`café`, publishing or binding with key `other` fails the topic check.
Key `ok` matches and leaves the overall result undetermined because the
ordinary exchange-name check is unsupported. An unsupported literal
queue name likewise leaves its queue write check undetermined while
independent exchange checks can still run. Dependent checks stay
undetermined for names that exceed the AMQP short-string limit of 255
UTF-8 bytes or contain control characters. Direct Reply-To, queue-name
shortcuts, plugin exchange types, other protocols and other authorization
backends are outside the evaluated subset.

[Capture evidence](capture-contract.md#preserve-the-meaning-of-missing-evidence),
[compare the same examples across captures](capture-comparison.md#compare-concrete-amqp-permission-checks).

For `basic.publish` questions, the same batch can also
[explain which declared queues are reachable](exchange-routing-coverage.md#explain-which-queues-a-publication-can-reach)
under those modeled checks.

### Broker source references

The plain-pattern permission checks were reviewed in the tagged sources for
the ranges above. The live suite runs the native AMQP examples on 4.2.9,
4.3.9, and 4.4.2.

RabbitMQ 4.3.9 validates substituted values during topic binding checks.
The 4.4 series varies by patch in topic permission expansion and validation.
Patterns with variable substitution remain undetermined on all these
versions. [4.3.9 internal backend](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.9/deps/rabbit/src/rabbit_auth_backend_internal.erl#L165-L237)
· [4.4.2 internal backend](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_auth_backend_internal.erl#L165-L242)

The 4.4 source review covered ordinary and topic grant matching, dispatch
for publish, consume and bind, and the exported permission and exchange
fields used by the audit. [4.4.0 internal backend](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.0/deps/rabbit/src/rabbit_auth_backend_internal.erl)
· [4.4.2 access control](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_access_control.erl)
· [4.4.2 channel](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_channel.erl)
· [4.4.2 definitions](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_definitions.erl)
· [4.4.0 to 4.4.1](https://github.com/rabbitmq/rabbitmq-server/compare/v4.4.0...v4.4.1)
· [4.4.1 to 4.4.2](https://github.com/rabbitmq/rabbitmq-server/compare/v4.4.1...v4.4.2)

| Evidence at the start of each range | RabbitMQ 4.2.0 | RabbitMQ 4.3.0 |
| --- | --- | --- |
| Internal backend and authorization dispatch | [Internal backend](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.0/deps/rabbit/src/rabbit_auth_backend_internal.erl#L140-L195), [access control](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.0/deps/rabbit/src/rabbit_access_control.erl#L329-L357) | [Internal backend](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.0/deps/rabbit/src/rabbit_auth_backend_internal.erl#L140-L210), [access control](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.0/deps/rabbit/src/rabbit_access_control.erl#L331-L359) |
| AMQP permission checks | [Publish](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.0/deps/rabbit/src/rabbit_channel.erl#L1171-L1220), [consume](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.0/deps/rabbit/src/rabbit_channel.erl#L1372-L1402), [bind](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.0/deps/rabbit/src/rabbit_channel.erl#L1787-L1813) | [Publish](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.0/deps/rabbit/src/rabbit_channel.erl#L1132-L1181), [consume](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.0/deps/rabbit/src/rabbit_channel.erl#L1341-L1371), [bind](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.0/deps/rabbit/src/rabbit_channel.erl#L1790-L1817) |
| Patch history | [4.2.0 through 4.2.9](https://github.com/rabbitmq/rabbitmq-server/compare/v4.2.0...v4.2.9) | [4.3.0 through 4.3.9](https://github.com/rabbitmq/rabbitmq-server/compare/v4.3.0...v4.3.9) |

| Evidence | RabbitMQ 4.2.9 | RabbitMQ 4.3.8 |
| --- | --- | --- |
| Internal permission matching and topic substitutions | [Internal backend](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_auth_backend_internal.erl#L160-L222) | [Internal backend](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_auth_backend_internal.erl#L160-L222) |
| Permission names and authorization dispatch | [Access control](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_access_control.erl#L331-L359) | [Access control](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_access_control.erl#L408-L436) |
| Publish and consume checks | [Publish](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_channel.erl#L1211-L1262), [consume](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_channel.erl#L1412-L1442) | [Publish](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_channel.erl#L1239-L1293), [consume](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_channel.erl#L1451-L1482) |
| Queue bind checks | [Dispatch](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_channel.erl#L2523-L2530), [binding checks](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_channel.erl#L1894-L1920) | [Dispatch](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_channel.erl#L2526-L2533), [binding checks](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_channel.erl#L1904-L1930) |
| Exchange export omissions and vhost defaults | [Exchange export](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_definitions.erl#L1091-L1114), [vhost exchanges](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_vhost.erl#L265-L281) | [Exchange export](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_definitions.erl#L1122-L1145), [vhost exchanges](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_vhost.erl#L264-L280) |
| Effective publish keys including header keys | [Message construction](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/mc_amqpl.erl#L588-L602) | [Message construction](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/mc_amqpl.erl#L567-L581) |
