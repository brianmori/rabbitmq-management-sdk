"""Project management responses into the credential-sanitized capture format."""

from __future__ import annotations

import json
import re
from itertools import count
from typing import TYPE_CHECKING

from pydantic import BaseModel, JsonValue

from rabbitmq_management_sdk._capture_text import _CREDENTIAL_TEXT, _REDACTED
from rabbitmq_management_sdk.topology.shovel import _capture_shovel_uri

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import ClusterDefinitionsResponse
    from rabbitmq_management_sdk.resources.v4.exchanges.schemas.exchange_response import ExchangeResponse
    from rabbitmq_management_sdk.resources.v4.queues.schemas.queue_response import QueueResponse

type JsonObject = dict[str, JsonValue]

_RUNTIME_COMPONENTS = {"operator_policy", "shovel", "vhost-limits"}
_CLUSTER_IDENTITIES = {"cluster_name", "internal_cluster_id"}
_ROUTE_KEYS = {
    "alternate-exchange",
    "dead-letter-exchange",
    "dead-letter-routing-key",
    "x-dead-letter-exchange",
    "x-dead-letter-routing-key",
}
_SHOVEL_RESOURCE_KEYS = {
    f"{side}-{field}" for side in ("src", "dest") for field in ("address", "exchange", "exchange-key", "queue")
}
_SHOVEL_KEYS = _SHOVEL_RESOURCE_KEYS | {"ack-mode", "src-protocol", "dest-protocol", "src-uri", "dest-uri"}
_SHOVEL_SETTING_TYPES: dict[str, tuple[type[object], ...]] = {
    "dest-add-forward-headers": (bool,),
    "dest-add-timestamp-header": (bool,),
    "dest-application-properties": (dict,),
    "dest-message-annotations": (dict,),
    "dest-predeclared": (bool,),
    "dest-properties": (dict,),
    "dest-publish-properties": (dict,),
    "dest-queue-args": (dict,),
    "reconnect-delay": (int, float),
    "src-consumer-args": (dict,),
    "src-consumer-name": (str,),
    "src-delete-after": (int, str),
    "src-delete-after-duration": (int,),
    "src-predeclared": (bool,),
    "src-prefetch-count": (int,),
    "src-queue-args": (dict,),
}
_QUEUE_STATS = {
    "consumers",
    "consumer_utilisation",
    "memory",
    "messages",
    "messages_ready",
    "messages_unacknowledged",
    "message_stats",
    "messages_by_priority",
    "messages_active_priorities",
    "messages_delayed",
    "next_delayed_at",
    "last_delayed_at",
    "delayed_retry",
}
_CREDENTIAL_KEY = re.compile(
    r"authorization|authentication|credential|password|passwd|passphrase|secret|token|"
    r"apikey|accesskey|privatekey|clientkey|cookie|sasl|^pwd$"
)


def _existing_placeholders(value: object) -> Iterator[str]:
    """Find placeholder strings throughout the bundle before replacing values."""
    if isinstance(value, str) and _REDACTED.fullmatch(value):
        yield value
    elif isinstance(value, BaseModel):
        for _, item in value:
            yield from _existing_placeholders(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _existing_placeholders(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _existing_placeholders(item)


class CaptureSanitizer:
    """Sanitize one bundle while preserving distinct redacted binding values."""

    def __init__(self, source: BaseModel | None = None) -> None:
        self._reserved_placeholders = set(_existing_placeholders(source))
        self._redaction_numbers = count(1)
        self._redactions: dict[str, str] = {}

    def _redact(self, value: JsonValue) -> JsonValue:
        if value is None or (isinstance(value, str) and _REDACTED.fullmatch(value)):
            return value
        canonical = json.dumps(value, sort_keys=True)
        placeholder = self._redactions.get(canonical)
        if placeholder is None:
            placeholder = f"[redacted {next(self._redaction_numbers)}]"
            while placeholder in self._reserved_placeholders:
                placeholder = f"[redacted {next(self._redaction_numbers)}]"
            self._redactions[canonical] = placeholder
        return placeholder

    def _opaque(self, value: JsonValue, *, keep_routes: bool = False) -> JsonValue:
        if isinstance(value, dict):
            return {
                key: item
                if keep_routes and key in _ROUTE_KEYS and (item is None or isinstance(item, str))
                else self._entry(key, item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self._opaque(item) for item in value]
        return self._redact(value) if isinstance(value, str) and _CREDENTIAL_TEXT.search(value) else value

    def _entry(self, key: str, value: JsonValue) -> JsonValue:
        if _CREDENTIAL_KEY.search(re.sub(r"[^a-z]", "", key.lower())):
            return self._redact(value)
        return self._opaque(value)

    def has_opaque_values(self, value: JsonValue) -> bool:
        """Identify credentials and redactions that cannot be compared across captures."""
        return _contains_redaction(value) or self._opaque(value) != value

    def shovel(self, value: JsonValue) -> JsonObject | None:
        """Preserve topology and transfer settings with credentials removed."""
        if not isinstance(value, dict):
            # Preserve invalid non-object evidence without storing its contents.
            return None
        result = {key: item for key, item in value.items() if key in _SHOVEL_KEYS}
        for key in _SHOVEL_RESOURCE_KEYS & result.keys():
            if not isinstance(result[key], str):
                result[key] = None
        for side in ("src", "dest"):
            key = f"{side}-uri"
            if key not in result:
                continue
            protocol = result.get(f"{side}-protocol", "amqp091")
            protocol = protocol if isinstance(protocol, str) else ""
            uri = result[key]
            if isinstance(uri, list):
                result[key] = [_capture_shovel_uri(item, protocol) if isinstance(item, str) else None for item in uri]
            elif isinstance(uri, str):
                result[key] = _capture_shovel_uri(uri, protocol)
            else:
                result[key] = None
        for key in ("ack-mode", "src-protocol", "dest-protocol"):
            if key in result:
                result[key] = self._opaque(result[key])
        for key, types in _SHOVEL_SETTING_TYPES.items():
            if key in value:
                item = value[key]
                result[key] = self._opaque(item) if type(item) in types else None
        return result

    def _parameter_value(self, component: str, value: JsonValue) -> JsonValue:
        if component == "shovel":
            return self.shovel(value)
        if component == "operator_policy":
            if not isinstance(value, dict):
                return None
            return {
                key: self._opaque(item, keep_routes=True) if key == "definition" else item
                for key, item in value.items()
                if key in {"apply-to", "definition", "pattern", "priority"}
            }
        return self._opaque(value)

    def definitions(self, definitions: ClusterDefinitionsResponse) -> JsonObject:
        data = definitions.model_dump(mode="json", by_alias=True, exclude_unset=True, exclude={"explanation"})
        for user in data.get("users", []):
            user["password_hash"] = "[redacted]"
        if "global_parameters" in data:
            data["global_parameters"] = [
                {"name": row.name, "value": row.value if isinstance(row.value, str) else None}
                for row in definitions.global_parameters
                if row.name in _CLUSTER_IDENTITIES
            ]
        if "parameters" in data:
            data["parameters"] = [
                {
                    "component": row.component,
                    "name": row.name,
                    "vhost": row.vhost,
                    "value": self._parameter_value(row.component, row.value),
                }
                for row in definitions.parameters
                if row.component in _RUNTIME_COMPONENTS
            ]
        for row in data.get("vhosts", []):
            row.pop("description", None)
            row.pop("tags", None)
            if row.get("metadata") is not None:
                row["metadata"].pop("description", None)
                row["metadata"].pop("tags", None)
            if "limits" in row:
                row["limits"] = self._opaque(row["limits"])
        for row in data.get("policies", []):
            row["definition"] = self._opaque(row["definition"], keep_routes=True)
        for section in ("queues", "exchanges", "bindings"):
            for row in data.get(section, []):
                if "arguments" in row:
                    row["arguments"] = self._opaque(row["arguments"], keep_routes=section != "bindings")
        return data

    def queue(self, queue: QueueResponse) -> JsonObject:
        data = queue.model_dump(mode="json", by_alias=True, exclude_unset=True, exclude=_QUEUE_STATS)
        if "effective_policy_definition" in data:
            data["effective_policy_definition"] = self._opaque(data["effective_policy_definition"], keep_routes=True)
        data["arguments"] = self._opaque(data["arguments"], keep_routes=True)
        return data

    def exchange(self, exchange: ExchangeResponse) -> JsonObject:
        data = exchange.model_dump(mode="json", by_alias=True, exclude_unset=True, exclude={"message_stats"})
        if "arguments" in data:
            data["arguments"] = self._opaque(data["arguments"], keep_routes=True)
        return data


def _contains_redaction(value: JsonValue) -> bool:
    if isinstance(value, str):
        return _REDACTED.fullmatch(value) is not None
    if isinstance(value, dict):
        return any(_contains_redaction(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_redaction(item) for item in value)
    return False
