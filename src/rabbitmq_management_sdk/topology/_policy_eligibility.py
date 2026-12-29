"""Queue type exclusions shared by policy resolution and inventory findings."""

from collections.abc import Collection

# A queue rejects the entire policy when its definition contains any of the
# queue type's unsupported keys. These are the exclusions for the modeled policy keys.
_STREAM_POLICY_KEYS = frozenset({"max-age", "stream-max-segment-size-bytes", "initial-cluster-size"})
_QUORUM_POLICY_KEYS = frozenset(
    {"delivery-limit", "dead-letter-strategy", "max-in-memory-length", "max-in-memory-bytes", "target-group-size"}
)
_CLASSIC_POLICY_KEYS = frozenset(
    {
        "max-priority",
        "queue-mode",
        "queue-master-locator",
        "ha-mode",
        "ha-params",
        "ha-sync-mode",
        "ha-promote-on-shutdown",
        "ha-promote-on-failure",
    }
)
_UNSUPPORTED_QUEUE_POLICY_KEYS = {
    "classic": _STREAM_POLICY_KEYS | _QUORUM_POLICY_KEYS,
    "quorum": _STREAM_POLICY_KEYS | _CLASSIC_POLICY_KEYS,
    "stream": _CLASSIC_POLICY_KEYS
    | _QUORUM_POLICY_KEYS
    | {
        "expires",
        "message-ttl",
        "dead-letter-exchange",
        "dead-letter-routing-key",
        "max-length",
        "overflow",
    },
}
_QUEUE_POLICY_ELIGIBILITY_KEYS = frozenset().union(*_UNSUPPORTED_QUEUE_POLICY_KEYS.values())


def _queue_policy_eligible(queue_type: str, settings: Collection[str]) -> bool:
    """Rule out a definition only when a captured key excludes this queue type."""
    excluded = _UNSUPPORTED_QUEUE_POLICY_KEYS.get(queue_type)
    return excluded is None or excluded.isdisjoint(settings)


def _excluded_queue_types(settings: Collection[str]) -> tuple[str, ...]:
    return tuple(kind for kind in _UNSUPPORTED_QUEUE_POLICY_KEYS if not _queue_policy_eligible(kind, settings))
