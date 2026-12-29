"""The holder of a dispatched call may settle that specific attempt once."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, NotRequired, Protocol, TypedDict

from elspeth.contracts.enums import CallEffect, CallStatus, CallType
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage

if TYPE_CHECKING:
    from elspeth.contracts.audit import Call
    from elspeth.contracts.call_data import CallPayload
    from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
    from elspeth.contracts.scheduler import TokenWorkItem


class CallAdmission(TypedDict):
    call_index: int
    call_type: CallType
    effect_class: CallEffect
    request_data: CallPayload
    state_id: NotRequired[str | None]
    operation_id: NotRequired[str | None]
    member_token: NotRequired[WorkerMembershipToken | None]
    work_item: NotRequired[TokenWorkItem | None]
    coordination_token: NotRequired[CoordinationToken | None]
    approved_prompt_artifact_hash: NotRequired[str | None]
    call_id: NotRequired[str | None]
    created_at: NotRequired[datetime | None]


class SettleCall(Protocol):
    def __call__(
        self,
        *,
        status: CallStatus,
        response_data: CallPayload | None = None,
        error: CallPayload | None = None,
        latency_ms: float | None = None,
        limiter_wait_ms: float | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        settled_at: datetime | None = None,
    ) -> Call: ...


@dataclass(frozen=True, slots=True)
class PendingCall:
    settle: SettleCall


class InvalidCallRequest(ValueError):
    def __init__(self, call_id: str):
        super().__init__("Call request cannot be serialized")
        self.call_id = call_id
