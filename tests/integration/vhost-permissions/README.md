# Sanitized vhost permissions and limits captures

These are offline replay tests. The [current live test suite](../../README.md)
uses **RabbitMQ 4.2.9 and 4.3.8**.

## Saved fixture provenance

The fixtures were refreshed on disposable brokers on 2026-12-13. They
project the Management API definitions for the selected vhosts and retain
version, vhost names, ordinary and topic grants, and vhost limits.

| Fixture and source broker | Evidence |
| --- | --- |
| [4.2.9](rmq-4.2.9.json) | Two integer caps on one vhost, only a connection cap on another, and topic declarations including an empty exchange string |
| [4.3.8](rmq-4.3.8.json) | An empty embedded vhost limit object and an explicitly empty topic permission section |

The broker was provisioned with these synthetic vhosts and principals. The
setup user's vhost grants were removed before capture. Patterns, exchange
names, and limit counts keep their captured values.
User records, password hashes, cluster metadata, routing resources and
unrelated parameters are excluded. Replay measures decoding of these
definitions. It performs no broker requests or authorization checks.
