from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from pydantic import Field, StrictInt

type _FinitePriorityFloat = Annotated[float, Field(strict=True, allow_inf_nan=False)]
type _CapturedPolicyPriority = StrictInt | _FinitePriorityFloat
# Keep existing request inputs that validate as integers on the integer path.
type _WritePolicyPriority = Annotated[int | _FinitePriorityFloat, Field(union_mode="left_to_right")]


class PolicyApplyTo(StrEnum):
    """Resource scopes accepted by regular RabbitMQ policies."""

    QUEUES = "queues"
    CLASSIC_QUEUES = "classic_queues"
    QUORUM_QUEUES = "quorum_queues"
    STREAMS = "streams"
    EXCHANGES = "exchanges"
    ALL = "all"


class OperatorPolicyApplyTo(StrEnum):
    """Resource scopes accepted by RabbitMQ operator policies."""

    QUEUES = "queues"
    CLASSIC_QUEUES = "classic_queues"
    QUORUM_QUEUES = "quorum_queues"
    STREAMS = "streams"
