"""Dedicated Azure Prompt Shields transport for authoring admission."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

import httpx
from pydantic import BaseModel, ConfigDict, Field

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.prompt_guard import (
    PROMPT_GUARD_MAX_DOCUMENTS_PER_CALL,
    PROMPT_GUARD_MAX_TEXT_CHARACTERS,
    PromptGuardCall,
    PromptGuardCallPlan,
    PromptGuardCallResult,
    PromptGuardClient,
    PromptGuardDecision,
    PromptGuardRequest,
    PromptGuardRequestUnavailable,
    PromptGuardUnsupportedInput,
)
from elspeth.core.canonical import stable_hash
from elspeth.plugins.infrastructure.clients.deadline import deadline_bound_async_client
from elspeth.web.composer.bounded_json import bounded_json_loads
from elspeth.web.prompt_guard_config import AZURE_PROMPT_SHIELDS_API_VERSION, AzurePromptGuardSettings, PromptGuardSettings

_MAX_RESPONSE_BYTES = 65_536


class _AzureAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    attack_detected: bool = Field(alias="attackDetected")


class _AzureResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    user_prompt_analysis: _AzureAnalysis | None = Field(default=None, alias="userPromptAnalysis")
    documents_analysis: list[_AzureAnalysis] | None = Field(default=None, alias="documentsAnalysis")


def _document_batches(request: PromptGuardRequest) -> tuple[tuple[str, ...], ...] | None:
    """Keep whole documents within the standalone API's count/character limits."""
    if len(request.user_prompt) > PROMPT_GUARD_MAX_TEXT_CHARACTERS:
        return None
    if not request.user_prompt and not any(request.documents):
        return None
    try:
        request.user_prompt.encode("utf-8")
        for document in request.documents:
            document.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if any(len(document) > PROMPT_GUARD_MAX_TEXT_CHARACTERS for document in request.documents):
        return None
    batches: list[tuple[str, ...]] = []
    current: list[str] = []
    characters = 0
    for document in request.documents:
        if current and (
            len(current) == PROMPT_GUARD_MAX_DOCUMENTS_PER_CALL or characters + len(document) > PROMPT_GUARD_MAX_TEXT_CHARACTERS
        ):
            batches.append(tuple(current))
            current = []
            characters = 0
        current.append(document)
        characters += len(document)
    if current or not batches:
        batches.append(tuple(current))
    return tuple(batches)


def _unique_json_object(pairs: list[tuple[str, object]]) -> object:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("Prompt guard response contains duplicate object keys")
    return dict(pairs)


def _admit_azure_response(body: bytes, *, document_count: int, has_user_prompt: bool) -> PromptGuardDecision:
    """Apply the row plugin's strict boolean/cardinality contract without row custody."""
    try:
        payload = bounded_json_loads(body.decode("utf-8"), label="Azure prompt guard response", object_pairs_hook=_unique_json_object)
        result = _AzureResponse.model_validate(payload)
    except ValueError:
        return PromptGuardDecision("unavailable", "invalid_response")
    user = result.user_prompt_analysis
    documents = result.documents_analysis
    if has_user_prompt and user is None:
        return PromptGuardDecision("unavailable", "invalid_response")
    if document_count and (documents is None or len(documents) != document_count):
        return PromptGuardDecision("unavailable", "invalid_response")
    if not document_count and documents:
        return PromptGuardDecision("unavailable", "invalid_response")
    if (user is not None and user.attack_detected) or (documents is not None and any(document.attack_detected for document in documents)):
        return PromptGuardDecision("blocked", "policy_blocked")
    return PromptGuardDecision("allow", "clean")


class AzurePromptGuardClient(PromptGuardClient):
    """One independent Azure endpoint; no runtime row/run identity or model keys."""

    def __init__(self, settings: AzurePromptGuardSettings, *, http_transport: httpx.AsyncBaseTransport | None = None) -> None:
        if type(settings) is not AzurePromptGuardSettings:
            raise AuditIntegrityError("Prompt guard factory requires owned Azure settings")
        self._settings = settings
        self._http_transport = http_transport
        self._request_client: ContextVar[httpx.AsyncClient] = ContextVar("azure_prompt_guard_request_client")
        self._policy_fingerprint = stable_hash(
            {
                "adapter": settings.adapter,
                "endpoint": settings.endpoint,
                "api_version": AZURE_PROMPT_SHIELDS_API_VERSION,
                "auth": "subscription_key",
                "timeout_seconds": settings.timeout_seconds,
                "max_prompt_characters": PROMPT_GUARD_MAX_TEXT_CHARACTERS,
                "max_document_characters": PROMPT_GUARD_MAX_TEXT_CHARACTERS,
                "max_documents_per_call": PROMPT_GUARD_MAX_DOCUMENTS_PER_CALL,
                "max_response_bytes": _MAX_RESPONSE_BYTES,
            }
        )

    @property
    def adapter(self) -> str:
        return "azure_prompt_shields"

    @property
    def policy_fingerprint(self) -> str:
        return self._policy_fingerprint

    @property
    def timeout_seconds(self) -> float:
        return self._settings.timeout_seconds

    @property
    def pack_characters(self) -> int:
        return PROMPT_GUARD_MAX_TEXT_CHARACTERS

    def plan_calls(self, request: PromptGuardRequest) -> PromptGuardCallPlan:
        if type(request) is not PromptGuardRequest:
            raise AuditIntegrityError("Prompt guard requires an owned immutable request")
        batches = _document_batches(request)
        if batches is None:
            return PromptGuardCallPlan(PromptGuardUnsupportedInput())
        calls: list[PromptGuardCall] = []
        offset = 0
        for documents in batches:
            payload = json.dumps(
                {"userPrompt": request.user_prompt, "documents": list(documents)},
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            calls.append(PromptGuardCall(payload, tuple(range(offset, offset + len(documents))), bool(request.user_prompt)))
            offset += len(documents)
        return PromptGuardCallPlan(tuple(calls))

    @asynccontextmanager
    async def request_context(self) -> AsyncIterator[None]:
        """Use one transport client for all physical calls of a request.

        Opening, using and closing the client share one failure mapping, so a
        transport that fails to open or close gives the request's decision.
        """
        try:
            async with asyncio.timeout(self.timeout_seconds):
                async with deadline_bound_async_client(
                    transport=self._http_transport,
                    timeout=self.timeout_seconds,
                    follow_redirects=False,
                    trust_env=False,
                    headers={
                        "Ocp-Apim-Subscription-Key": self._settings.subscription_key.get_secret_value(),
                        "Accept-Encoding": "identity",
                    },
                ) as client:
                    token = self._request_client.set(client)
                    try:
                        yield
                    finally:
                        self._request_client.reset(token)
        except TimeoutError:
            raise PromptGuardRequestUnavailable(PromptGuardDecision("unavailable", "timeout")) from None
        except httpx.TimeoutException:
            raise PromptGuardRequestUnavailable(PromptGuardDecision("unavailable", "timeout")) from None
        except InvalidHTTPHeaderValue:
            raise PromptGuardRequestUnavailable(PromptGuardDecision("unavailable", "invalid_http_header_value")) from None
        except httpx.HTTPError:
            raise PromptGuardRequestUnavailable(PromptGuardDecision("unavailable", "service_error")) from None

    async def inspect_call(self, call: PromptGuardCall) -> PromptGuardCallResult:
        if type(call) is not PromptGuardCall:
            raise AuditIntegrityError("Prompt guard requires an owned physical call")
        try:
            client = self._request_client.get()
        except LookupError:
            raise AuditIntegrityError("Prompt guard physical call lacks a request context") from None
        url = f"{self._settings.endpoint}/contentsafety/text:shieldPrompt?api-version={AZURE_PROMPT_SHIELDS_API_VERSION}"
        # Content headers follow the encoded body's length and type.
        headers = {"Content-Length": str(len(call.payload)), "Content-Type": "application/json"}
        try:
            return await self._send_call(client, call, url=url, headers=headers)
        except httpx.TimeoutException:
            return PromptGuardCallResult(PromptGuardDecision("unavailable", "timeout"), True)
        except httpx.TransportError:
            return PromptGuardCallResult(PromptGuardDecision("unavailable", "service_error"), True)

    async def _send_call(
        self, client: httpx.AsyncClient, call: PromptGuardCall, *, url: str, headers: dict[str, str]
    ) -> PromptGuardCallResult:
        async with client.stream("POST", url, content=call.payload, headers=headers) as response:
            if response.status_code != 200:
                return PromptGuardCallResult(
                    PromptGuardDecision("unavailable", "service_error"),
                    response.status_code == 429 or 500 <= response.status_code <= 599,
                )
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                return PromptGuardCallResult(PromptGuardDecision("unavailable", "invalid_response"))
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=4096):
                if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                    return PromptGuardCallResult(PromptGuardDecision("unavailable", "invalid_response"))
                body.extend(chunk)
            return PromptGuardCallResult(
                _admit_azure_response(bytes(body), document_count=len(call.document_indexes), has_user_prompt=call.carries_user_prompt)
            )


def build_prompt_guard_client(settings: PromptGuardSettings) -> PromptGuardClient:
    if type(settings) is not AzurePromptGuardSettings:
        raise AuditIntegrityError("Prompt guard factory requires owned Azure settings")
    return AzurePromptGuardClient(settings)
