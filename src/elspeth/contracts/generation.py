"""LLM failure and retry contracts shared by clients, retry loops and the run page."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast, get_args

from elspeth.contracts.call_data import LLMErrorCategory, ModelRefusal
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
    kind: Literal["service_away", "one_request", "startup"] | ModelRefusal
    since: datetime
    until: datetime | None
    step: str | None = None
    key_entry: str | None = None


# The codes of a 429 that ends with money, not with fewer requests.
EXHAUSTED_CREDIT_CODES = frozenset(
    {
        "credit_balance_exhausted",
        "insufficient_quota",
        "organization_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "api_key_spend_limit_exceeded",
        "organization_usage_limit_exceeded",
    }
)


def model_refusal(status: int | None, *, code: object = None, gateway_code: str | None = None) -> ModelRefusal | None:
    """Only an explicit balance code distinguishes exhausted credit from throttling."""
    if status == 401 or gateway_code in ("upstream_unauthorized", "inbound_authentication_failed"):
        return "key_refused"
    if status == 402 or (status == 429 and type(code) is str and code in EXHAUSTED_CREDIT_CODES):
        return "no_credit"
    return None


def refusal_category(category: LLMErrorCategory) -> ModelRefusal | None:
    return cast(ModelRefusal, category) if category in get_args(ModelRefusal) else None


# TIER-2: Provider failures are scoped to the calling query.
class LLMClientError(PluginRetryableError):
    """Provider failure with an optional recorded semantic call identity."""

    category: LLMErrorCategory = "client"
    call_id: str | None = None
    # Whether the service itself is busy or away. Another retryable failure can
    # belong to the one request. Used by the live run only and never recorded.
    service_away: bool = False

    def __init__(self, message: str, *, retryable: bool = False, refusal: ModelRefusal | None = None) -> None:
        super().__init__(message, retryable=retryable)
        if refusal is not None:
            self.category = refusal

    @property
    def refusal(self) -> ModelRefusal | None:
        """A final call refusal that can clear during the run."""
        return refusal_category(self.category)

    @property
    def wait_for_service(self) -> bool:
        return self.retryable or self.refusal is not None


# TIER-2: The provider refused authentication for this request.
class ModelKeyRefused(LLMClientError):
    def __init__(self) -> None:
        super().__init__("The model service refused the key.", refusal="key_refused")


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
