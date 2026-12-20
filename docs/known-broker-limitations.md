# Known broker limitations

## Non-ASCII virtual-host definitions exports

Live verification against RabbitMQ 4.2.9, 4.3.6, 4.3.8, 4.3.9, and 4.4.2 found that
`GET /api/definitions/{vhost}` can return HTTP 200 with incomplete JSON when the
vhost name contains `é`. The response stops immediately after the `explanation`
field's colon. Creating, reading, and deleting the same vhost work correctly.
The SDK's URL path encoding is also verified independently with captured
request paths.

The broker streams the JSON response after sending status 200. The 4.4.2
live check reproduced the same truncation as the older brokers. The SDK
raises `MalformedResponseError` when it cannot decode the incomplete body.
[4.3.6 exporter](https://raw.githubusercontent.com/rabbitmq/rabbitmq-server/v4.3.6/deps/rabbitmq_management/src/rabbit_mgmt_wm_definitions.erl)
· [4.4.2 exporter](https://github.com/rabbitmq/rabbitmq-server/blob/v4.4.2/deps/rabbitmq_management/src/rabbit_mgmt_wm_definitions.erl)

HTTP status and response validity are separate checks. The broker can send a
success status before finishing the body; the client still needs a complete
JSON document:

```mermaid
sequenceDiagram
    participant SDK as SDK client
    participant Broker as RabbitMQ
    SDK->>Broker: GET /api/definitions/{vhost}
    Broker-->>SDK: HTTP 200 headers
    Broker-->>SDK: JSON body stops at explanation field
    Note over SDK: JSON decoding fails
    SDK-->>SDK: Raise MalformedResponseError
```

The live test
[test_non_ascii_vhost_export_surfaces_broker_streaming_failure](../tests/live/test_client_boundaries.py) documents this
specific failure as an expected failure. It accepts a complete, correctly
parsed response if a broker version fixes the issue. Other malformed-response
patterns and HTTP failures still fail the test.

This limitation is separate from standard URL encoding and from the successful
queue, exchange, binding, and UTF-8 authentication round trips. Verify the
export produced by your broker before relying on it as an offline capture.

The versions above identify the reproduced failure; they do not establish
whether every later patch is affected. If an incomplete body is saved to a
file, `ClusterAuditor.from_files()` raises `TopologyLoadError` while decoding
it. See the auditing guide's
[error table](topology-auditing.md#diagnose-loading-and-analysis-errors) for the
different loading boundaries. The auditor requires a cluster-wide export;
a valid single-vhost export has a different schema and is not interchangeable.

## Immediate dead lettering from an AMQP 1.0 shovel source on 4.2.9

On RabbitMQ 4.2.9, an `on-confirm` shovel with an AMQP 1.0 source immediately
dead-lettered the test message with reason `rejected` when its full AMQP 0-9-1
destination refused the publish. The quorum source had a delivery limit of 1.
On 4.3.9 and 4.4.2, the message was retried and parked with reason
`delivery_limit` after a second rejection. This difference comes from the
broker's source settlement for a destination nack.
[Shovel verification by source protocol](shovel-safety.md#when-a-full-destination-rejects-a-publish)
