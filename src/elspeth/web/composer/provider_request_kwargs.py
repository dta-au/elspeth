"""Composer request options and messages sent to LiteLLM."""

from collections.abc import Mapping, Sequence
from typing import Literal, NotRequired, TypedDict

from elspeth.contracts.composer_provider_request import FunctionTool, ProviderMessage
from elspeth.web.composer.advisor_output import AdvisorResponseFormat
from elspeth.web.composer.reasoning import ReasoningEffort


class OpenRouterReasoning(TypedDict):
    effort: ReasoningEffort


class OpenRouterUsage(TypedDict):
    include: bool


class OpenRouterProvider(TypedDict):
    require_parameters: Literal[True]


class ProviderRequestOptions(TypedDict):
    model: str
    num_retries: Literal[0]
    max_retries: Literal[0]
    max_tokens: NotRequired[int]
    tools: NotRequired[Sequence[FunctionTool]]
    temperature: NotRequired[float]
    seed: NotRequired[int]
    reasoning: NotRequired[OpenRouterReasoning]
    reasoning_effort: NotRequired[ReasoningEffort]
    api_base: NotRequired[str]
    api_key: NotRequired[str]
    response_format: NotRequired[AdvisorResponseFormat]
    provider: NotRequired[OpenRouterProvider]
    timeout: NotRequired[float]
    headers: NotRequired[Mapping[str, str]]
    extra_headers: NotRequired[dict[str, str]]
    usage: NotRequired[OpenRouterUsage]


class ProviderRequestKwargs(ProviderRequestOptions):
    messages: list[ProviderMessage]
