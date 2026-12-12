"""Validate operator-policy rows for one topology construction."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import ValidationError

from rabbitmq_management_sdk.topology.models import NodeKind
from rabbitmq_management_sdk.topology.policy_routes import _apply_to_matches

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from rabbitmq_management_sdk.resources.v4.admin.schemas.export_response import (
        ClusterExportParameter,
        OperatorPolicyParameterValue,
    )

type _NamedPolicySettings = tuple[str, Mapping[str, object]]
type _QueueOperatorCandidates = tuple[tuple[_NamedPolicySettings, ...], frozenset[str]]


@dataclass(frozen=True, slots=True)
class _OperatorPolicyRow:
    """A captured declaration, with None representing a malformed value."""

    vhost: str
    name: str
    value: OperatorPolicyParameterValue | None


class _OperatorPolicyIndex:
    """Share validated wire values in capture order during construction only."""

    def __init__(self, parameters: Iterable[ClusterExportParameter]) -> None:
        rows: list[_OperatorPolicyRow] = []
        by_vhost: dict[str, list[_OperatorPolicyRow]] = defaultdict(list)
        for parameter in parameters:
            if parameter.component != "operator_policy":
                continue
            try:
                value = parameter.as_operator_policy()
            except ValidationError:
                value = None
            else:
                if value is None:
                    continue
            row = _OperatorPolicyRow(parameter.vhost, parameter.name, value)
            rows.append(row)
            by_vhost[row.vhost].append(row)

        self.rows = tuple(rows)
        self._by_vhost = {vhost: tuple(entries) for vhost, entries in by_vhost.items()}
        self._queue_candidates: dict[tuple[str, str], _QueueOperatorCandidates] = {}

    def for_queue_type(self, vhost: str, queue_type: str) -> _QueueOperatorCandidates:
        """Reuse scope filtering across queues of one type in a vhost."""
        scope = (vhost, queue_type)
        if (cached := self._queue_candidates.get(scope)) is not None:
            return cached

        candidates: list[_NamedPolicySettings] = []
        malformed: set[str] = set()
        for row in self._by_vhost.get(vhost, ()):
            if row.value is None:
                # A malformed declaration can hide any scope in its vhost.
                malformed.add(row.name)
            elif _apply_to_matches(row.value.apply_to, NodeKind.QUEUE, queue_type):
                candidates.append((row.name, row.value.definition.root))
        result = (tuple(candidates), frozenset(malformed))
        self._queue_candidates[scope] = result
        return result
