# RabbitMQ 4.2.9 topology replay

The original test declarations were reapplied to a fresh disposable RabbitMQ
4.2.9 broker on 2026-12-13. The definitions are sanitized with `AuditCapture`.
The paired resource lists record actual Management API responses, with and
without `disable_stats=true`. [Provenance](provenance.json) records the image,
capture window, endpoints, and hashes.

The fixture preserves the original queue and exchange routes, policy ties,
quorum membership, and competing-shovel cases. The 4.2.9 definitions export
omits the internal cluster ID and the unreferenced internal exchange. The
exchange is present in the captured observations. Tests supply a comparison
identity explicitly when they compare these captures.
