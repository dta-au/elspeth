"""What a failed model request says about the service: away or busy, or possibly this one request.

Each SDK makes its own exception here, from an answer or a transport failure
below it, so the tests follow what an installed SDK really raises.
"""

from collections.abc import Callable
from functools import partial
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from litellm.llms.custom_httpx.http_handler import HTTPHandler
from openai import AzureOpenAI

from elspeth.contracts.chat_parts import ChatMessage
from elspeth.contracts.errors import RuntimePreflightFailedError
from elspeth.contracts.generation import ModelCheckRefused
from elspeth.core.landscape.execution_repository import ExecutionRepository
from elspeth.plugins.infrastructure.clients.llm import (
    AuditedLLMClient,
    LLMClientError,
    NetworkError,
    RateLimitError,
    ServerError,
    _provider_error,
)
from elspeth.plugins.transforms.llm.providers.bedrock import _redacted_bedrock_error
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import make_context
from tests.fixtures.mock_audit import mock_audit_authority
from tests.unit.plugins.llm.test_transform import _make_config, _make_transform_with_mock_provider

_BEDROCK_MODEL = "bedrock/anthropic.claude-3-haiku-20240307-v1:0"


def _azure(transport: httpx.MockTransport) -> Any:
    return AzureOpenAI(
        azure_endpoint="https://service.invalid",
        api_key="key",
        api_version="2024-10-21",
        max_retries=0,
        http_client=httpx.Client(transport=transport),
    )


class _LiteLLMBedrock:
    """The completion surface that the audited client calls, over the installed LiteLLM."""

    def __init__(self, transport: httpx.MockTransport) -> None:
        self.chat = self
        self.completions = self
        self._transport = transport

    def create(self, **kwargs: Any) -> Any:
        import litellm

        return litellm.completion(
            **kwargs,
            num_retries=0,
            aws_access_key_id="id",
            aws_secret_access_key="secret",  # secret-scan: allow-this-line
            aws_region_name="us-east-1",
            client=HTTPHandler(client=httpx.Client(transport=self._transport)),
        )


def _failure(
    make: Callable[[httpx.MockTransport], Any],
    model: str,
    answer: int | type[httpx.TransportError],
    message: str = "no",
    *,
    preflight: bool = False,
) -> LLMClientError:
    def respond(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, int):
            return httpx.Response(answer, json={"message": message}, request=request)
        raise answer("no", request=request)

    execution = Mock(spec=ExecutionRepository)
    execution.begin_call.side_effect = partial(begin_recording, execution)
    execution.allocate_call_index.return_value = 0
    execution.allocate_operation_call_index.return_value = 0
    authority = mock_audit_authority()
    client = AuditedLLMClient(
        execution=execution,
        state_id=None if preflight else "state-1",
        operation_id="check" if preflight else None,
        coordination_token=authority["coordination_token"] if preflight else None,
        member_token=None if preflight else authority["member_token"],
        work_item=None if preflight else authority["work_item"],
        run_id="test-run",
        telemetry_emit=lambda _event: None,
        underlying_client=make(httpx.MockTransport(respond)),
        provider="test",
    )
    with pytest.raises(LLMClientError) as caught:
        client.chat_completion(model=model, messages=[ChatMessage(role="user", content="text")])
    record = execution.record_operation_call if preflight else execution.record_call
    recorded = record.call_args.kwargs["error"]
    assert recorded.retryable is caught.value.retryable
    if answer in (401, 402, 403):
        assert recorded.message == "LLM provider request failed"
        assert recorded.category == {401: "key_refused", 402: "no_credit", 403: "client"}[answer]
        assert _provider_error(recorded.category).refusal == caught.value.refusal
    return caught.value


_SDKS = pytest.mark.parametrize(("make", "model"), [(_azure, "deployment"), (_LiteLLMBedrock, _BEDROCK_MODEL)], ids=["azure", "bedrock"])
type _Answer = int | type[httpx.TransportError]

_AWAY: dict[_Answer, type[LLMClientError]] = {
    429: RateLimitError,
    502: ServerError,
    503: ServerError,
    521: ServerError,
    522: ServerError,
    523: ServerError,
    529: ServerError,
    httpx.ConnectError: NetworkError,
    httpx.ConnectTimeout: NetworkError,
    httpx.ProxyError: NetworkError,
}
_PERHAPS_THIS_REQUEST: dict[_Answer, type[LLMClientError]] = {
    408: NetworkError,
    500: ServerError,
    504: ServerError,
    507: ServerError,
    520: ServerError,
    524: ServerError,
    httpx.ReadTimeout: NetworkError,
    httpx.RemoteProtocolError: NetworkError,
}
_REFUSED: tuple[_Answer, ...] = (400, 401, 403, 404, 409, 422, httpx.UnsupportedProtocol, httpx.LocalProtocolError)


@_SDKS
@pytest.mark.parametrize("status", [401, 402, 403])
def test_refusal_survives_startup_and_row_dispatch(make: Callable[[httpx.MockTransport], Any], model: str, status: int) -> None:
    row = _failure(make, model, status, "Access denied")
    check = _failure(make, model, status, "Access denied", preflight=True)
    reason = "LLM provider request failed"
    if make is _LiteLLMBedrock:
        row, check = _redacted_bedrock_error(row), _redacted_bedrock_error(check)
        reason = "Bedrock LLM request failed"
    assert type(row) is type(check) is LLMClientError and str(row) == str(check) == reason
    transform, provider = _make_transform_with_mock_provider(_make_config(provider="azure" if make is _azure else "bedrock"))
    provider.runtime_preflight.side_effect = check
    ctx = make_context()
    ctx.operation_id = "check"
    with pytest.raises(RuntimePreflightFailedError) as caught:
        transform.runtime_preflight(ctx)
    assert isinstance(caught.value.cause, ModelCheckRefused) is (status in (401, 402))
    assert not caught.value.retryable
    assert row.refusal == check.refusal == {401: "key_refused", 402: "no_credit", 403: None}[status]
    assert (
        str(caught.value.cause)
        == {401: "The model service refused the key.", 402: "The model service reports no credit.", 403: reason}[status]
    )


@pytest.mark.parametrize(("message", "category"), [("prompt is too long", "context_length"), ("content policy", "content_policy")])
def test_413_preserves_the_specific_refusal(message: str, category: str) -> None:
    error = _failure(_azure, "deployment", 413, message)
    assert error.category == category and not error.retryable and not error.service_away


@pytest.mark.parametrize(
    "message",
    [
        "Rate limit reached for tokens per min (TPM)",
        "Request too large for deployment on tokens per min (TPM): Limit 1000, Requested 1100",
        "Busy, shrink your context window",
        "See our content policy",
    ],
)
@_SDKS
def test_a_429_is_asked_again_whatever_its_text_says(make: Callable[[httpx.MockTransport], Any], model: str, message: str) -> None:
    busy = _failure(make, model, 429, message)
    assert isinstance(busy, RateLimitError) and busy.retryable and busy.service_away


@pytest.mark.parametrize("status", [409, 413, 424])
def test_refusal_status_wins_over_rate_limit_text(status: int) -> None:
    error = _failure(_azure, "deployment", status, "Rate limit exceeded")
    assert error.category == "client" and not error.retryable and not error.service_away


@_SDKS
@pytest.mark.parametrize(("answer", "kind"), [*_AWAY.items(), *_PERHAPS_THIS_REQUEST.items()])
def test_a_passing_failure_is_tried_again(
    make: Callable[[httpx.MockTransport], Any], model: str, answer: _Answer, kind: type[LLMClientError]
) -> None:
    error = _failure(make, model, answer)
    assert (type(error), error.retryable) == (kind, True)


@pytest.mark.parametrize("answer", _REFUSED)
def test_a_refused_request_is_not_tried_again(answer: _Answer) -> None:
    assert _failure(_azure, "deployment", answer).retryable is False


@_SDKS
@pytest.mark.parametrize("answer", [*_AWAY, *_PERHAPS_THIS_REQUEST])
def test_the_failure_says_whether_the_service_is_away(make: Callable[[httpx.MockTransport], Any], model: str, answer: _Answer) -> None:
    assert _failure(make, model, answer).service_away is (answer in _AWAY)


@pytest.mark.parametrize("answer", _REFUSED)
def test_a_refused_request_does_not_say_that_the_service_is_away(answer: _Answer) -> None:
    assert _failure(_azure, "deployment", answer).service_away is False


@pytest.mark.parametrize(
    ("kind", "away"), [(ServerError, True), (ServerError, False), (NetworkError, True), (NetworkError, False), (RateLimitError, True)]
)
def test_bedrock_keeps_what_the_failure_says_about_the_service(kind: Callable[[str], LLMClientError], away: bool) -> None:
    error = kind("text")
    error.service_away = away
    redacted = _redacted_bedrock_error(error)
    assert (type(redacted), redacted.service_away) == (type(error), away)


def test_a_failure_from_the_record_does_not_say_that_the_service_is_away_now() -> None:
    assert _provider_error("server").service_away is False
    assert _provider_error("network").service_away is False
