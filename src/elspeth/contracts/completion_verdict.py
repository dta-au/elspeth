"""HTTP judges the contract header, JSON and choice structure. The LLM judges finish reason and content."""

from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum

from elspeth.contracts.call_data import LLMCallError, LLMCallResponse
from elspeth.contracts.enums import CallStatus
from elspeth.contracts.errors import FrameworkBugError, TransformErrorReason
from elspeth.contracts.malformed_response import MalformedResponseError, MalformedResponseReason
from elspeth.contracts.trust_boundary import trust_boundary

TERMINAL_COMPLETION_ERROR_TYPE = "UnusableCompletion"
MALFORMED_COMPLETION_ERROR_TYPE = "MalformedResponseError"

type CompletionCheck = Callable[[str], TransformErrorReason | None]


class CompletionVerdict(StrEnum):
    """Audit classification for a completion that contains text."""

    USABLE = "usable"
    LENGTH = "llm.nonempty_length"
    CONTENT_FILTER = "llm.nonempty_content_filter"
    UNEXPECTED_FINISH = "llm.unexpected_finish_reason"

    @property
    def status(self) -> CallStatus:
        return CallStatus.SUCCESS if self is CompletionVerdict.USABLE else CallStatus.ERROR

    def error(self, response: LLMCallResponse) -> LLMCallError | None:
        if self is CompletionVerdict.USABLE:
            return None
        return LLMCallError(
            type=MALFORMED_COMPLETION_ERROR_TYPE if self is CompletionVerdict.UNEXPECTED_FINISH else TERMINAL_COMPLETION_ERROR_TYPE,
            message=self.value,
            retryable=False,
            pricing_model=response.pricing_model,
            provider_cost=response.provider_cost,
            provider_cost_source=response.provider_cost_source,
            category="content_policy" if self is CompletionVerdict.CONTENT_FILTER else "response_processing",
        )


def accepts_finish_reason(finish_reason: object) -> bool:
    """Whether a finish reason permits the caller to use a non-empty completion."""
    return finish_reason is None or finish_reason == "stop"


def classify_completion(finish_reason: object) -> CompletionVerdict:
    if accepts_finish_reason(finish_reason):
        return CompletionVerdict.USABLE
    if finish_reason == "length":
        return CompletionVerdict.LENGTH
    if finish_reason == "content_filter":
        return CompletionVerdict.CONTENT_FILTER
    return CompletionVerdict.UNEXPECTED_FINISH


def completion_error(
    finish_reason: object, response: LLMCallResponse, completion_check: CompletionCheck | None = None
) -> LLMCallError | None:
    """Determine the semantic result before the only append of a nonblank completion.

    The caller supplies its declared output contract. A terminal finish takes
    precedence over any parsing failure. Only owned reason codes enter the audit.
    """
    verdict = classify_completion(finish_reason)
    if completion_check is None or verdict not in (CompletionVerdict.USABLE, CompletionVerdict.LENGTH):
        return verdict.error(response)
    if verdict is CompletionVerdict.LENGTH:
        reason = "response_truncated"
    else:
        failure = completion_check(response.content)
        if failure is None:
            return None
        reason = failure["reason"]
        if reason not in ("json_parse_failed", "invalid_json_type", "missing_output_field", "field_type_mismatch"):
            raise FrameworkBugError("Unexpected failure from the structured output validator")
    return LLMCallError(
        type="MalformedGenerationError",
        message=reason,
        retryable=True,
        pricing_model=response.pricing_model,
        provider_cost=response.provider_cost,
        provider_cost_source=response.provider_cost_source,
        category="response_processing",
    )


@trust_boundary(
    tier=3,
    source="SDK response snapshot retained as LLM call evidence",
    source_param="raw_response",
    suppresses=("R5",),
    invariant="Raises MalformedResponseError unless the first choice contains the same non-empty message text and an explicit string or null finish reason.",
    test_ref="tests/unit/plugins/test_p5_llm_audit_sweep.py::test_sdk_evidence_reader_requires_a_readable_first_choice",
    test_fingerprint="2c28844e21eb5cde443eb269cee28596c5f941d60a2424bef9ba4415c908fef8",
)
def read_completion_finish_reason(raw_response: object, content: str) -> str | None:
    reason = MalformedResponseReason.COMPLETION_ENVELOPE
    if not isinstance(raw_response, Mapping):
        raise MalformedResponseError("SDK completion evidence must be an object", reason=reason)
    choices = raw_response["choices"] if "choices" in raw_response else None
    if not isinstance(choices, Sequence) or isinstance(choices, (str, bytes)) or not choices or not isinstance(choices[0], Mapping):
        raise MalformedResponseError("SDK completion evidence has no valid first choice", reason=reason)
    choice = choices[0]
    message = choice["message"] if "message" in choice else None
    raw_content = message["content"] if isinstance(message, Mapping) and "content" in message else None
    if not isinstance(raw_content, str) or raw_content != content or not raw_content.strip():
        raise MalformedResponseError("SDK completion evidence does not match the returned content", reason=reason)
    if "finish_reason" not in choice:
        raise MalformedResponseError("SDK completion evidence has no finish reason field", reason=reason)
    finish_reason = choice["finish_reason"]
    if finish_reason is not None and not isinstance(finish_reason, str):
        raise MalformedResponseError("SDK completion evidence has an invalid finish reason", reason=reason)
    return finish_reason
