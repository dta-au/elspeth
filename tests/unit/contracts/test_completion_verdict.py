"""Decide the semantic result before committing provider response evidence."""

import pytest

from elspeth.contracts.call_data import LLMCallResponse
from elspeth.contracts.completion_verdict import completion_error
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.token_usage import TokenUsage


@pytest.fixture
def completion() -> LLMCallResponse:
    return LLMCallResponse(
        content="not json",
        model="test-model",
        raw_response={},
        usage=TokenUsage.known(prompt_tokens=4, completion_tokens=2),
        pricing_model="test-price",
    )


@pytest.mark.parametrize("finish", [None, "stop"])
def test_declared_output_controls_semantic_status(completion: LLMCallResponse, finish: str | None) -> None:
    assert completion_error(finish, completion) is None
    assert completion_error(finish, completion, lambda _: None) is None
    error = completion_error(finish, completion, lambda _: {"reason": "json_parse_failed", "error": "private diagnostic"})
    assert error is not None and error.retryable and error.type == "MalformedGenerationError"
    assert error.message == "json_parse_failed" and error.category == "response_processing"
    assert error.pricing_model == completion.pricing_model


@pytest.mark.parametrize(
    ("finish", "message", "retryable"),
    [
        ("length", "response_truncated", True),
        ("content_filter", "llm.nonempty_content_filter", False),
        ("unknown value", "llm.unexpected_finish_reason", False),
    ],
)
def test_finish_precedes_structured_check(completion: LLMCallResponse, finish: str, message: str, retryable: bool) -> None:
    def unexpected(_: str) -> None:
        raise AssertionError("terminal or truncated response must not be parsed")

    error = completion_error(finish, completion, unexpected)
    assert error is not None and error.retryable is retryable and error.message == message
    without_contract = completion_error(finish, completion)
    assert without_contract is not None and not without_contract.retryable


def test_unrelated_failure_cannot_become_a_retryable_generation(completion: LLMCallResponse) -> None:
    with pytest.raises(FrameworkBugError, match="structured output"):
        completion_error("stop", completion, lambda _: {"reason": "api_error"})
