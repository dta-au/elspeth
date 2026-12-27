"""LLM failure and retry contracts shared by clients, retry loops and the run page."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast, get_args

from elspeth.contracts.call_data import LLMErrorCategory
from elspeth.contracts.errors import PluginRetryableError, RejectedAttempt, TransformErrorCategory, TransformErrorReason

GenerationReason = Literal[
    "json_parse_failed",
    "invalid_json_type",
    "missing_output_field",
    "field_type_mismatch",
    "response_truncated",
    "empty_completion",
    "unexpected_tool_calls",
    "malformed_response",
]


@dataclass(frozen=True, slots=True)
class ModelWaitNotice:
    kind: Literal["service_away", "one_request", "startup"]
    since: datetime
    until: datetime | None


# TIER-2: Provider failures are scoped to the calling query.
class LLMClientError(PluginRetryableError):
    """Provider failure with an optional recorded semantic call identity."""

    category: LLMErrorCategory = "client"
    call_id: str | None = None
    # Whether the service itself is busy or away. Another retryable failure can
    # belong to the one request. Used by the live run only and never recorded.
    service_away: bool = False

    def __init__(self, message: str, *, retryable: bool = False, key_refused: bool = False) -> None:
        super().__init__(message, retryable=retryable)
        self.key_refused = key_refused


# TIER-2: The provider refused authentication for this request.
class ModelKeyRefused(LLMClientError):
    def __init__(self) -> None:
        super().__init__("The model service refused the key.")


# TIER-2: Another generation can satisfy the same request.
class MalformedGenerationError(LLMClientError):
    """A rejected reply can be requested again without signalling overload."""

    category: LLMErrorCategory = "response_processing"

    def __init__(
        self,
        reason: TransformErrorCategory,
        *,
        call_id: str | None = None,
        details: TransformErrorReason | None = None,
        message: str | None = None,
    ) -> None:
        if reason not in get_args(GenerationReason):
            raise ValueError("Unknown generation failure")
        super().__init__(message or reason, retryable=True)
        self.reason = cast(GenerationReason, reason)
        self.call_id = call_id
        self.details: TransformErrorReason = details if details is not None else {"reason": self.reason}

    def rejection(self) -> RejectedAttempt:
        if not self.call_id:
            raise RuntimeError("A rejected generation requires a recorded semantic call")
        return {"call_id": self.call_id, "reason": self.reason}

    def exhausted(self, attempts: int = 1) -> TransformErrorReason:
        return {**self.details, "attempts": attempts}
