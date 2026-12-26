"""What a failed model request says about the service: away or busy, or possibly this one request.

Each SDK makes its own exception here, from an answer or a transport failure
below it, so the tests follow what an installed SDK really raises.
"""

from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from litellm.llms.custom_httpx.http_handler import HTTPHandler
from openai import AzureOpenAI

from elspeth.contracts.chat_parts import ChatMessage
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
from tests.fixtures.mock_audit import mock_item_audit_authority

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


def _failure(make: Callable[[httpx.MockTransport], Any], model: str, answer: int | type[httpx.TransportError]) -> LLMClientError:
    def respond(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, int):
            return httpx.Response(answer, json={"message": "no"}, request=request)
        raise answer("no", request=request)

    execution = Mock(spec=ExecutionRepository)
    execution.allocate_call_index.return_value = 0
    client = AuditedLLMClient(
        execution=execution,
        state_id="state-1",
        run_id="test-run",
        telemetry_emit=lambda _event: None,
        underlying_client=make(httpx.MockTransport(respond)),
        provider="test",
        **mock_item_audit_authority(),
    )
    with pytest.raises(LLMClientError) as caught:
        client.chat_completion(model=model, messages=[ChatMessage(role="user", content="text")])
    assert execution.record_call.call_args.kwargs["error"].retryable is caught.value.retryable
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
