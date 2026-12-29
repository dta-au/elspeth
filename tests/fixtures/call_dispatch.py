"""Collect the terminal arguments in client doubles that inspect complete calls."""

from typing import Any

from elspeth.contracts.call_dispatch import PendingCall
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE


def begin_recording(self: Any, **admission: Any) -> PendingCall:
    operation = admission.get("operation_id") is not None
    for opposite in ("state_id", "member_token", "work_item") if operation else ("operation_id", "coordination_token"):
        admission.pop(opposite, None)
    admission.pop("effect_class")

    def settle(**outcome: Any) -> Any:
        outcome["created_at"] = outcome.pop("settled_at", None)
        outcome.setdefault("source_call_id", None)
        outcome.setdefault("token_usage", UNKNOWN_TOKEN_USAGE)
        writer = self.record_operation_call if operation else self.record_call
        return writer(**admission, **outcome)

    return PendingCall(settle)
