# Request and response models

Request models help Python callers build declarations. Response models read
RabbitMQ's JSON. Those inputs have different naming rules, even when they
describe the same resource.

## Request construction

Requests accept Python field names and wire aliases. Managers serialize them
with wire aliases before sending them to RabbitMQ:

```python
from rabbitmq_management_sdk import ClassicQueueRequest, QueueRequest

request = QueueRequest(
    arguments=ClassicQueueRequest(dead_letter_exchange="failures"),
)
body = request.model_dump(by_alias=True, exclude_none=True)
assert body["arguments"]["x-dead-letter-exchange"] == "failures"
```

The manager may further apply its documented strict/compatibility behavior.

`QuorumQueueRequest` accepts `max_length_bytes`, `message_ttl`, and `expires`.
Quorum request dictionaries that supply these fields or their `x-` aliases
now validate and send values that earlier SDK releases ignored. Both
serialization modes send configured values, including zero where allowed.
[Quorum declaration example](quorum-queue-configuration.md#declare-byte-limits-message-ttl-and-queue-expiry)

`QuorumQueueRequest` and `PolicyDefinition` accept `member_placement_tag`, a
nonempty string preserved exactly. Use `x-member-placement-tag` in raw queue
arguments and `member-placement-tag` in raw regular or operator policy
definitions. A raw policy dictionary continues to accept the wire key, which
previously passed through as an extra. It now validates as a known field.
For a manual wire dump, use `model_dump(by_alias=True, exclude_none=True)`
to emit the hyphenated key. Unknown policy plugin keys still pass through,
and an unset tag is omitted in both serialization modes.
[Quorum member placement example](quorum-queue-configuration.md#choose-a-member-placement-tag-key)

Pass a finite `int` or `float` as the priority for a regular or operator
policy. For example, `priority=1.5` is sent to RabbitMQ as `1.5` and preserved
in the response. This also applies to the stream retention helper.

Stream declarations and new policy definitions share RabbitMQ's case-sensitive
retention age format. Use `7D` for seven days. To change age and byte retention
on a running stream, see the [management HTTP lifecycle example](stream-lifecycle.md).

`StreamQueueRequest` accepts `initial_offset` or `x-stream-initial-offset` as
a strict integer from `0` through `2**62 - 1`, inclusive. Both serialization
modes send explicit zero and omit the argument when its value is `None`.
[Declare a stream with an initial offset](stream-lifecycle.md#set-the-initial-log-offset-at-creation)

## Broker version checks on writes

`RabbitMQClient` selects managers by API major version. The tested v4 brokers
are RabbitMQ 4.2.9, 4.3.9, and 4.4.2. Managers obtained from the client use its detected
broker version or configured `version_override` for write checks. Queue,
regular policy, and operator-policy writes check delayed retry and
disconnected-consumer timeout settings. Shovel writes check
`src-consumer-name` for all source protocols. When the serialized payload
contains a guarded setting and the broker is older than 4.3.0, the SDK raises
`UnsupportedBrokerFeatureError` before the HTTP write. Checks apply in both
serialization modes. Unset values and custom policy keys retain their normal
serialization behavior.

On RabbitMQ 4.2, `ClassicQueueRequest` and `StreamQueueRequest` accept
`consumer_timeout` or `x-consumer-timeout` for the legacy channel timeout.
Request dictionaries now send these previously ignored values on 4.2. For
those two queue types, the SDK raises `UnsupportedBrokerFeatureError` before
the PUT when this argument targets a known 4.3 or newer broker.
The error exposes the first version without that behavior as `removed_in`.
Quorum declarations accept the key on all three tested versions. [4.2 timeout handling](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbit/src/rabbit_channel.erl#L2679-L2692) · [4.3 timeout changes](https://github.com/rabbitmq/rabbitmq-server/releases/tag/v4.3.0#consumer-timeouts-are-no-longer-evaluated-for-classic-queues-and-streams)

When the serialized stream arguments include `x-stream-initial-offset`, the
SDK raises `UnsupportedBrokerFeatureError` before the PUT on a known broker
below 4.4.0. RabbitMQ checks the `rabbitmq_4.4.0` feature flag at declaration
time. An HTTP 400 refusal from the broker surfaces as `BadRequestError` with
the broker's reason.
[RabbitMQ 4.4.2 stream declaration validation](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbit/src/rabbit_stream_queue.erl#L199-L221)

For `x-member-placement-tag` in a quorum declaration or `member-placement-tag`
in a regular or operator policy, the SDK raises `UnsupportedBrokerFeatureError`
before the PUT on a known broker below 4.4.0. The version check reads the
serialized wire key, regardless of the spelling used to construct the request.

Directly constructed queue, policy, operator-policy, and shovel managers can
receive a `RabbitMQVersion` through `broker_version`. Without a version, those
managers send the request to RabbitMQ for handling. Include the broker version
when callers need early rejection of known incompatible features. RabbitMQ still
checks permission and feature availability. Offline topology audits use the
broker version recorded in the capture. [Write compatibility tests](../tests/integration/test_versioned_writes.py)

## Management write redirects

The HTTPX2 adapter follows a write redirect only for HTTP 307 or 308. Each hop
must stay on the same origin (scheme, host, and port), use a single redirect URL
without embedded credentials, and preserve the HTTP method and body. For a
DELETE, each original query parameter must keep its values. For example, a
redirect for `queues.delete(..., options=QueueDeleteOptions(if_empty=True))`
must carry `if-empty=true` exactly once.

The adapter raises `TransportError` before sending a rejected follow-up. The
SDK's default retry policy propagates that error immediately. If a proxy uses
301, 302, or 303 for writes, or redirects writes from HTTP to HTTPS, configure
the client to use the final management endpoint directly. Same-origin proxies
can use 307 or 308 and retain the deletion conditions. GET requests continue
to use HTTPX2's redirect handling and credential scoping. The configured
redirect limit applies to both reads and writes.

## Response parsing

Responses recognize the exact wire names. A captured argument named
`dead_letter_exchange` is an ordinary custom argument; only
`x-dead-letter-exchange` declares a queue's dead-letter exchange.

Definitions argument maps, exchange observations' argument maps, policy
definitions, and exported vhost limits use native Pydantic dictionary schemas.
Known wire keys are typed, while additional keys accept any JSON value:

```python
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ClusterDefinitionsResponse,
)

captured = {
    "queues": [{
        "name": "orders",
        "vhost": "/",
        "durable": True,
        "auto_delete": False,
        "arguments": {
            "x-queue-type": "classic",
            "x-dead-letter-exchange": "failures",
            "dead_letter_exchange": {"custom": [None, "data"]},
        },
    }],
}
definitions = ClusterDefinitionsResponse.model_validate(captured)
arguments = definitions.queues[0].arguments

assert arguments.dead_letter_exchange == "failures"
assert arguments.root == captured["queues"][0]["arguments"]
assert definitions.model_dump(by_alias=True, exclude_unset=True) == captured
```

The validated dictionary is the source for serialization and typed properties.
Custom keys are not renamed, absent keys are not invented, and ordinary dumps
retain explicit nulls. Known values follow Pydantic's usual validation and
coercion rules. Queue observations continue to use their separate, typed
per-queue-type response models.

`QuorumQueueResponse.member_placement_tag` retains the echoed JSON. Older
brokers can echo unfamiliar queue arguments, including values other than
strings. In definitions, `ExportQueueArguments.member_placement_tag` exposes
the captured string and its `root` retains the exact wire key and raw JSON.
Regular, operator, and effective policy definitions, including the exported
operator runtime-parameter view, expose the string through the same Python
attribute. In response maps, a literal `member_placement_tag` key remains
custom data. Use `model_dump(by_alias=True, exclude_unset=True)` to preserve
explicit nulls and distinguish them from omission.

Policy responses and definitions exports preserve the legacy
`queue-leader-locator` values `random` and `least-leaders` exactly as captured.
Exported `x-queue-leader-locator` queue arguments also preserve `min-masters`.
The policy request model uses `client-local` and `balanced` for new policies.
See RabbitMQ 4.3.6's [policy validation](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.6/deps/rabbit/src/rabbit_policies.erl#L174-L184)
and [queue leader locator values](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.6/deps/rabbit/src/rabbit_queue_location.erl#L30-L39).

`QueueResponse` retains `x-max-length-bytes` in captured classic, quorum, and
stream argument maps. Queue observations and definitions exports reject
boolean values for this key and preserve explicit nulls. The optional
top-level placement fields on `QueueResponse` include
`members`, `leader`, and `online`. Topology construction copies these lists
into immutable evidence for declared quorum queues. See
[quorum resilience capture inputs](quorum-resilience.md#capture-and-interpret-the-evidence).

`QuorumQueueResponse.message_ttl` retains the observed `x-message-ttl` value,
including zero. `QuorumQueueResponse.expires` retains the observed `x-expires`
queue expiry. Both fields accept integer durations or explicit nulls and
reject booleans. A wire dump with `by_alias=True` and `exclude_unset=True`
preserves explicit nulls and omits absent keys.

By default, both `ExportQueueArguments` and `QuorumQueueResponse` require
integers or explicit nulls for `x-delivery-limit`, `x-delayed-retry-min`,
`x-delayed-retry-max`, `x-consumer-timeout` and
`x-consumer-disconnected-timeout`. Booleans, floats and numeric strings
fail validation. This prevents a captured `true` from satisfying a
[delivery limit of one](policy-inventory.md#check-quorum-delivery-policy-contracts).
The definitions argument model is shared across queue types.

`StreamQueueResponse.initial_offset` preserves the echoed JSON value in
queue reads with or without statistics. A supported declaration echoes an
integer. Older brokers can echo other JSON under the same key. In
definitions, `ExportQueueArguments.initial_offset` returns the captured
integer if present. Use `arguments.root` to inspect the literal wire key,
distinguish an explicit null from absence, or read a historical value of a
different type. The Python name `initial_offset` stays a literal custom key
when it appears in an exported argument map.

`StreamQueueResponse.stream_max_segment_size` accepts an integer or null
under `x-stream-max-segment-size-bytes`. Queue reads reject booleans,
floating-point numbers and numeric strings for this field. This preserves
integer identity when [comparing stream inputs](capture-comparison.md#compare-stream-configuration-evidence).

`QueueResponse` exposes quorum runtime statistics introduced in RabbitMQ 4.3 when captured.
`messages_by_priority` maps integer priorities to ready-message counts.
`messages_active_priorities` counts occupied priority levels, and
`messages_delayed` counts messages awaiting delayed retry. The optional
`next_delayed_at` and `last_delayed_at` timestamps are Unix milliseconds.
`delayed_retry` preserves the broker's display string. Older responses and
requests that disable stats can omit these fields. Absent values read as
`None`, and captured zero counts and empty maps are preserved.
The [audit capture sanitizer](capture-contract.md#sanitization-in-the-supported-collector)
removes these runtime fields when collecting or loading a bundle.
[RabbitMQ 4.3.8 queue metrics](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbit/src/rabbit_quorum_queue.erl#L661-L708)

Unknown resource metadata is normally ignored for forward compatibility.
Extensible dictionaries have their own preservation rules instead of applying
`extra="allow"` to every response.

## Whole-list pagination

Queue and exchange `list_all()` and `list_by_vhost()` validate page numbers,
page sizes, and counts across the listing. The managers verify each page's
reported item count and the final filtered count, and reject duplicate
`(vhost, name)` identities. An inconsistent listing raises
`MalformedResponseError`. Successful listings preserve broker order.
`queues.list_streams()` validates every queue page before filtering for streams.

RabbitMQ reports `total_count` before name filtering and `filtered_count`
after filtering. An empty listing can return page 1 with `page_count=0`.
[RabbitMQ 4.2.9 pagination](https://github.com/rabbitmq/rabbitmq-server/blob/v4.2.9/deps/rabbitmq_management/src/rabbit_mgmt_util.erl#L543-L578)
· [RabbitMQ 4.3.8 pagination](https://github.com/rabbitmq/rabbitmq-server/blob/v4.3.8/deps/rabbitmq_management/src/rabbit_mgmt_util.erl#L555-L590)

Use `list_page()` or `list_page_by_vhost()` for an individual `Page` and its
metadata. Sequential reads can miss replacements that leave counts unchanged,
so they cannot prove an atomic snapshot.

## List queues by declaring user

On RabbitMQ 4.3 or later, call `client.queues.list_by_user("orders-service")` with the
raw username. The method fetches every matching page across virtual hosts and
supports the same `name`, `use_regex`, `page_size`, and `disable_stats` options
as `list_all()`. RabbitMQ filters by the user who originally declared each
queue. A known older broker raises `UnsupportedBrokerFeatureError` before
the request. [RabbitMQ HTTP API](https://www.rabbitmq.com/docs/http-api-reference#get-apiusersuserqueues)

## Diagnostic text and wire dumps

Default `str()` and `repr()` omit the Basic Auth password, shovel source and
destination URIs, and exported user password hashes and runtime parameter
values. This applies to shovel request, parameter, and status models and to
nested values in definitions and shovel envelopes.

Direct field access, `model_dump()`, `model_dump_json()`, and shovel API
payloads still carry their original values. Treat explicit wire dumps and
authorization headers as sensitive. Custom fields and arguments may also
contain secrets. For offline audit bundles, see the
[capture sanitization contract](capture-contract.md#sanitization-in-the-supported-collector).

## Constructing and serializing argument maps

Use the explicit `from_fields()` factory for Python-name construction:

```python
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ExportQueueArguments,
)

arguments = ExportQueueArguments.from_fields(dead_letter_exchange="failures")
assert arguments.model_dump() == {"x-dead-letter-exchange": "failures"}

literal = ExportQueueArguments.from_wire({"dead_letter_exchange": "custom"})
assert literal.dead_letter_exchange is None
assert literal.model_dump() == {"dead_letter_exchange": "custom"}
```

`from_fields()` translates recognized Python names and then validates the
complete result through Pydantic, including additional plugin keys. Migrate
`ExportQueueArguments(dead_letter_exchange="failures")` to the factory above.
This migration also applies to the other response argument maps, response
policy definitions, and `VhostExportLimits`. Request constructors are unchanged.

For captured dictionaries, use `model_validate()` or `model_validate_json()`;
`from_wire()` is a thin alias for `model_validate()`. Ordinary constructors
also interpret literal wire keys. These paths share Pydantic's normal schema
validation, without a custom constructor or a separate validation pass.
Argument maps are `RootModel` values: `.root` holds the validated dictionary
and typed properties read it directly.

Argument-map dumps always contain dictionary keys in their wire spelling,
regardless of `by_alias`. `include` and `exclude` select dictionary keys.
`exclude_none=True` follows Pydantic's TypedDict serialization rules and removes
null entries. To preserve captured nulls, use ordinary dumps or
`model_dump(by_alias=True, exclude_unset=True)` without `exclude_none=True`.

Model freezing is shallow. It prevents reassigning fields or typed properties,
but it does not make nested dictionaries and lists immutable. Existing
argument-map instances are revalidated when passed through a map validation
entry point.

## Strict validation

Python, JSON, nested response, and `TypeAdapter` validation use the same native
schema. Runtime options such as `strict=True` are not replaced by an internal
validation call:

```python
from pydantic import ValidationError
from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
    ExportQueueArguments,
)

assert ExportQueueArguments.model_validate({"x-max-length": "100"}).max_length == 100
try:
    ExportQueueArguments.model_validate({"x-max-length": "100"}, strict=True)
except ValidationError:
    pass
else:
    raise AssertionError("strict validation must reject a numeric string")
```

This is Pydantic's strict validation, separate from the SDK client's `strict`
setting that controls declaration serialization.

Captured policy definitions require integer JSON values for known integer
settings such as `message-ttl` and `max-length-bytes`. Policy priorities in
exports and management responses accept finite integers and fractions.

## Reloading Python-name dumps

Response validation now defaults to wire names. To reload a response dumped
with Python field names, explicitly opt into those names:

```python
from rabbitmq_management_sdk import PolicyResponse

response = PolicyResponse.model_validate({
    "name": "limits",
    "vhost": "/",
    "pattern": "^orders$",
    "priority": 1,
    "apply-to": "queues",
    "definition": {"max-length": 100},
})
python_data = response.model_dump()
assert PolicyResponse.model_validate(python_data, by_name=True) == response

wire_json = response.model_dump_json(by_alias=True)
assert PolicyResponse.model_validate_json(wire_json) == response
```

This opt-in does not reinterpret keys inside captured argument or policy maps.
Use request models when constructing new declarations. Direct Pydantic
validation raises `ValidationError`; managers and captured-file loading retain
their documented SDK exception boundaries.

## Implementation

`resources/base.py` keeps shared value settings in `RabbitMQBase`, request
naming rules in `RabbitMQRequest`, and wire parsing rules in
`RabbitMQResponse`. Domain models may specialize unknown-field handling.

`resources/_argument_map.py` supplies a `RootModel` and a PEP 728 TypedDict base
whose additional entries are `JsonValue`. Domain TypedDicts declare optional
keys in their exact wire spelling. Pydantic validates both the declared keys
and the additional JSON entries in its ordinary pipeline. Export and API
policy responses share the same schema. Typed accessors only read validated
data; no field-set mutation, custom constructor, or custom serializer is used.

Regression coverage is in `tests/unit/test_resource_models.py`,
`tests/unit/test_export_response.py`, and
`tests/integration/test_topology_argument_maps.py`. The complex topology
captures verify that the resulting graph and findings remain unchanged.
