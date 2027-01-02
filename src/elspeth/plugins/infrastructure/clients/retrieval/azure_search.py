"""Azure AI Search provider for RAG retrieval."""

from __future__ import annotations

import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol, Self, TypedDict, cast

import httpx
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from elspeth.contracts.audited_url import fingerprint_url
from elspeth.contracts.call_data import HTTPCallRequest, RawCallPayload
from elspeth.contracts.call_dispatch import InvalidCallRequest
from elspeth.contracts.call_mode import CallModeSession, ReplaySSRFRequest, SourceRequestNotSentError
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import CallEffect, CallType, RunMode
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue, require_bearer_token, require_http_header_value
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES, KnownSentValues
from elspeth.contracts.malformed_response import MalformedResponseError, MalformedResponseReason, ResponseRefusedError
from elspeth.contracts.probes import CollectionReadinessResult
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT, scrub_text_for_audit
from elspeth.contracts.trust_boundary import trust_boundary
from elspeth.core.security.web import (
    NetworkError,
    SSRFBlockedError,
    SSRFSafeRequest,
    validate_archived_ssrf_request,
    validate_literal_ip_for_ssrf,
    validate_url_for_ssrf,
)
from elspeth.core.url_validation import parse_credential_url_components
from elspeth.plugins.infrastructure.clients.fingerprinting import fingerprint_headers, safe_http_error_text
from elspeth.plugins.infrastructure.clients.http import HTTPResponseBodyRefused, ResponseParse
from elspeth.plugins.infrastructure.clients.response_text import ResponseAdmissionError, decode_response_text, parse_response_json
from elspeth.plugins.infrastructure.clients.retrieval.base import RetrievalError, RetrievalNotSentError
from elspeth.plugins.infrastructure.clients.retrieval.types import RetrievalChunk

if TYPE_CHECKING:
    from elspeth.contracts.audit_protocols import CallRecorder
    from elspeth.contracts.contexts import LimiterProtocol
    from elspeth.plugins.infrastructure.clients.base import TelemetryEmitCallback


_AZURE_SEARCH_MANAGED_IDENTITY_SUFFIX = ".search.windows.net"
_AZURE_SEARCH_TOKEN_SCOPE = "https://search.azure.com/.default"
_AZURE_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_SKIP_ID_MAX_BYTES = 256

AzureSearchAuthMode = Literal["api_key", "managed_identity"]


class _SearchAdmission(NamedTuple):
    chunks: list[RetrievalChunk]
    skipped_items: list[dict[str, Any]]


class _RetainedSkipId(TypedDict):
    id: str | int | None


class _OmittedSkipId(TypedDict):
    id_status: Literal["invalid", "oversize", "redacted"]


def _skip_id(value: object) -> _RetainedSkipId | _OmittedSkipId:
    """Keep a complete, safe identifier or explain its absence. Never persist a prefix."""
    if value is None:
        return {"id": None}
    if type(value) is int and -(2**53) < value < 2**53:
        return {"id": value}
    if type(value) is not str or not value:
        return {"id_status": "invalid"}
    # Each code point costs at least one byte plus the enclosing quotes.
    if len(value) > _SKIP_ID_MAX_BYTES - 2:
        return {"id_status": "oversize"}
    try:
        size = len(canonical_json(value).encode("utf-8"))
    except ValueError:
        return {"id_status": "invalid"}
    if size > _SKIP_ID_MAX_BYTES:
        return {"id_status": "oversize"}
    if scrub_text_for_audit(value) == REDACTED_SECRET_TEXT:
        return {"id_status": "redacted"}
    return {"id": value}


def _search_results(response: Mapping[str, object]) -> list[object]:
    if "value" not in response:
        raise MalformedResponseError("Azure AI Search response missing 'value' array", reason=MalformedResponseReason.SEARCH_SHAPE)
    results = response["value"]
    if type(results) is not list:
        raise MalformedResponseError(
            f"Azure AI Search response 'value' must be an array, got {type(results).__name__}", reason=MalformedResponseReason.SEARCH_SHAPE
        )
    return results


# azure-identity asks the managed identity endpoint up to six times, each with
# 2 s to connect and azure-core's 300 s to read, and pauses 75 s in all.
LONGEST_TOKEN_REQUEST_SECONDS = 6 * (2 + 300) + 75


class _ManagedIdentityCredential(Protocol):
    def get_token(self, *scopes: str) -> Any:
        """Return an Azure access token for the requested scopes."""
        ...

    def close(self) -> None:
        """Release credential-owned resources."""
        ...


def _is_azure_search_managed_identity_hostname(hostname: str) -> bool:
    """Return True for Azure AI Search hostnames eligible for managed identity."""
    return hostname.lower().endswith(_AZURE_SEARCH_MANAGED_IDENTITY_SUFFIX)


class AzureSearchProviderConfig(BaseModel):
    """Configuration for Azure AI Search provider."""

    # Validation errors never echo the authored input: it carries api_key.
    model_config = {"extra": "forbid", "frozen": True, "hide_input_in_errors": True}

    endpoint: str = Field(repr=False)
    index: str

    auth_mode: AzureSearchAuthMode | None = None
    api_key: str | None = Field(default=None, repr=False)
    use_managed_identity: bool = False
    api_version: str = "2024-07-01"

    search_mode: Literal["vector", "keyword", "hybrid", "semantic"] = "hybrid"
    request_timeout: float = 30.0

    vector_field: str = "contentVector"
    semantic_config: str | None = None

    # Index field mapping. Defaults match the historical hardcoded names; an
    # index built by the portal's import wizard uses chunk / chunk_id / title.
    content_field: str = "content"
    id_field: str = "id"
    title_field: str | None = None
    url_field: str | None = None
    select: tuple[str, ...] | None = None
    # Operator-authored OData $filter, sent verbatim. Never built from row data.
    filter: str | None = None

    # Client id of a user-assigned managed identity; unset selects the
    # system-assigned identity.
    client_id: str | None = None

    @field_validator("content_field", "id_field", "title_field", "url_field", "vector_field")
    @classmethod
    def validate_field_name(cls, v: str | None, info: ValidationInfo) -> str | None:
        if v is not None and not _AZURE_FIELD_NAME.fullmatch(v):
            raise ValueError(f"{info.field_name} must be an Azure AI Search field name (letters, digits, underscores), got {v!r}")
        return v

    @field_validator("select")
    @classmethod
    def validate_select(cls, v: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if v is not None:
            if not v:
                raise ValueError("select must name at least one field when set")
            for name in v:
                if not _AZURE_FIELD_NAME.fullmatch(name):
                    raise ValueError(f"select entries must be Azure AI Search field names, got {name!r}")
        return v

    @field_validator("filter")
    @classmethod
    def validate_filter(cls, v: str | None) -> str | None:
        if v is not None:
            if not v.strip():
                raise ValueError("filter must not be blank when set")
            if any(c in v for c in "\r\n\x00"):
                raise ValueError("filter must not contain newlines or null bytes")
        return v

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, v: str) -> str:
        parsed, hostname, username, password = parse_credential_url_components(v)
        if parsed is None:
            raise ValueError("endpoint must be a valid URL")
        if parsed.scheme != "https":
            raise ValueError("endpoint must use HTTPS scheme")
        if not hostname:
            raise ValueError("endpoint must have a hostname")
        if username or password:
            raise ValueError("endpoint must not include embedded credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("endpoint must not include query strings or fragments")
        try:
            validate_literal_ip_for_ssrf(hostname)
        except SSRFBlockedError:
            raise ValueError("endpoint literal IP is blocked by SSRF policy") from None
        return v

    @field_validator("index")
    @classmethod
    def validate_index_name(cls, v: str) -> str:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", v):
            raise ValueError(
                f"index must contain only alphanumeric characters, hyphens, and underscores (and start with alphanumeric), got {v!r}."
            )
        return v

    @field_validator("api_version")
    @classmethod
    def validate_api_version(cls, v: str) -> str:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(-preview)?", v):
            raise ValueError(f"api_version must match YYYY-MM-DD or YYYY-MM-DD-preview format, got {v!r}")
        return v

    @field_validator("api_key")
    @classmethod
    def validate_api_key_format(cls, v: str | None) -> str | None:
        if v is not None:
            require_http_header_value(v, "api-key", config_field="api_key")
            if len(v) > 256:
                raise ValueError(f"api_key exceeds maximum length of 256, got {len(v)}")
        return v

    @model_validator(mode="after")
    def validate_auth(self) -> Self:
        if not self.api_key and not self.use_managed_identity:
            raise ValueError("Specify either api_key or use_managed_identity=true")
        if self.api_key and self.use_managed_identity:
            raise ValueError("Specify only one of api_key or use_managed_identity")
        if self.use_managed_identity:
            hostname = urllib.parse.urlparse(self.endpoint).hostname
            if hostname is None or not _is_azure_search_managed_identity_hostname(hostname):
                raise ValueError(
                    "managed identity Azure Search endpoints must use a hostname ending in "
                    f"{_AZURE_SEARCH_MANAGED_IDENTITY_SUFFIX!r}; use api_key auth or add an operator-controlled "
                    "endpoint allowlist before enabling managed identity for other hosts"
                )
        inferred_mode: AzureSearchAuthMode = "managed_identity" if self.use_managed_identity else "api_key"
        if self.auth_mode is not None and self.auth_mode != inferred_mode:
            raise ValueError(f"auth_mode {self.auth_mode!r} does not match configured authentication method {inferred_mode!r}")
        if self.client_id is not None and not self.use_managed_identity:
            raise ValueError("client_id requires use_managed_identity=true")
        object.__setattr__(self, "auth_mode", inferred_mode)
        return self

    @model_validator(mode="after")
    def validate_semantic_config(self) -> Self:
        if self.search_mode == "semantic" and not self.semantic_config:
            raise ValueError("semantic search_mode requires semantic_config")
        return self

    @model_validator(mode="after")
    def validate_select_covers_mapped_fields(self) -> Self:
        if self.select is not None:
            mapped = [name for name in (self.content_field, self.id_field, self.title_field, self.url_field) if name is not None]
            missing = [name for name in mapped if name not in self.select]
            if missing:
                raise ValueError(f"select must include the mapped fields {missing!r}; Azure returns only selected fields")
        return self


# Score normalization ranges per search mode
# (https://learn.microsoft.com/en-us/azure/search/hybrid-search-ranking).
# BM25 has no upper limit, so the keyword ceiling is a clamp, not a bound.
# Hybrid @search.score is an RRF sum: each fused query contributes at most
# 1/(1 + 60), and this provider fuses one text and one vector query.
_RRF_K = 60
_SCORE_RANGES: dict[str, tuple[float, float]] = {
    "keyword": (0.0, 50.0),
    "vector": (0.0, 1.0),
    "hybrid": (0.0, 2 / (1 + _RRF_K)),
    "semantic": (0.0, 4.0),
}

# Semantic ranking reports its 0-4 score separately; @search.score stays BM25.
_SCORE_KEYS: dict[str, str] = {
    "keyword": "@search.score",
    "vector": "@search.score",
    "hybrid": "@search.score",
    "semantic": "@search.rerankerScore",
}


class AzureSearchProvider:
    """Azure AI Search implementation of RetrievalSearcher.

    Uses a single AuditedHTTPClient for connection pooling across searches.
    The client's state_id and token_id are updated per-call for correct
    audit scoping. This is safe because row processing is serial within
    a transform — no concurrent calls to search().
    """

    def __init__(
        self,
        config: AzureSearchProviderConfig,
        *,
        execution: CallRecorder,
        run_id: str,
        telemetry_emit: TelemetryEmitCallback,
        limiter: LimiterProtocol | None = None,
        call_mode_session: CallModeSession | None = None,
    ) -> None:
        from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient

        self._config = config
        self._execution = execution
        self._run_id = run_id
        self._telemetry_emit = telemetry_emit
        self._limiter = limiter
        self._call_mode_session = call_mode_session

        self._search_url = f"{config.endpoint.rstrip('/')}/indexes/{config.index}/docs/search?api-version={config.api_version}"
        self._score_range = _SCORE_RANGES[config.search_mode]
        self._score_key = _SCORE_KEYS[config.search_mode]

        # Per-search skipped item tracking — allows callers to include
        # skip counts in audit records without changing the protocol.
        self.last_skipped_count: int = 0
        self.last_skipped_reasons: list[dict[str, Any]] = []
        self._managed_identity_credential: _ManagedIdentityCredential | None = None

        # Shared HTTP client for connection pooling. Created once, reused
        # across all search() calls. state_id is updated per-call.
        headers = {"Content-Type": "application/json"}
        if self._config.api_key:
            headers["api-key"] = self._config.api_key
        self._http_client = AuditedHTTPClient(
            post_effect=CallEffect.PAID if config.search_mode == "semantic" else CallEffect.READS,
            execution=self._execution,
            state_id="__init__",  # Updated per-call in _execute_search
            run_id=self._run_id,
            telemetry_emit=self._telemetry_emit,
            timeout=self._config.request_timeout,
            limiter=self._limiter,
            headers=headers,
            known_sent_values=KnownSentValues((self._config.api_key,)) if self._config.api_key else NO_KNOWN_SENT_VALUES,
            call_mode_session=call_mode_session,
            archived_auth_for_replay=(
                call_mode_session is not None and call_mode_session.mode is RunMode.REPLAY and config.use_managed_identity
            ),
            semantic_managed_identity_verify=(
                call_mode_session is not None and call_mode_session.mode is RunMode.VERIFY and config.use_managed_identity
            ),
        )

    def _auth_headers(self) -> tuple[dict[str, str], KnownSentValues]:
        if self._config.api_key:
            return {"api-key": self._config.api_key}, KnownSentValues((self._config.api_key,))
        if self._config.use_managed_identity:
            if self._call_mode_session is not None and self._call_mode_session.mode is RunMode.REPLAY:
                # HTTP replay binds the exact archived credential fingerprint
                # to the source call without constructing an Azure credential.
                return {}, NO_KNOWN_SENT_VALUES
            credential = self._get_managed_identity_credential()
            try:
                from azure.core.exceptions import AzureError

                token = credential.get_token(_AZURE_SEARCH_TOKEN_SCOPE)
            except AzureError as exc:
                raise RetrievalNotSentError(
                    f"Azure managed identity token acquisition failed for {self._config.endpoint} index {self._config.index!r}: {exc}",
                    cause="token_unavailable",
                    retryable=False,
                ) from exc
            bearer = token.token
            if type(bearer) is not str or not bearer:
                raise RetrievalNotSentError(InvalidHTTPHeaderValue.message, cause="token_unavailable", retryable=False)
            try:
                require_bearer_token(bearer)
            except InvalidHTTPHeaderValue:
                raise RetrievalNotSentError(InvalidHTTPHeaderValue.message, cause="token_unavailable", retryable=False) from None
            return {"Authorization": f"Bearer {bearer}"}, KnownSentValues((bearer,))
        return {}, NO_KNOWN_SENT_VALUES

    def _get_managed_identity_credential(self) -> _ManagedIdentityCredential:
        if self._managed_identity_credential is None:
            # ManagedIdentityCredential, never DefaultAzureCredential: the default
            # chain tries EnvironmentCredential first, so a host carrying service
            # principal variables would authenticate as that principal while the
            # audit trail records auth_mode=managed_identity.
            try:
                from azure.identity import ManagedIdentityCredential
            except ImportError as exc:
                raise RetrievalNotSentError(
                    "Azure managed identity token acquisition failed: azure-identity is not installed. "
                    "Install elspeth with the 'azure' extra or use api_key authentication.",
                    cause="token_unavailable",
                    retryable=False,
                ) from exc
            client_id = self._config.client_id
            credential = ManagedIdentityCredential(client_id=client_id) if client_id is not None else ManagedIdentityCredential()
            self._managed_identity_credential = cast(_ManagedIdentityCredential, credential)
        return self._managed_identity_credential

    def _safe_request(self, url: str, *, state_id: str | None = None, operation_id: str | None = None) -> SSRFSafeRequest:
        """Validate a live URL or an exact archived DNS pin for replay."""
        session = self._call_mode_session
        try:
            if session is not None and session.mode is RunMode.REPLAY:
                archived = session.replay_ssrf_request(
                    original_url=url,
                    call_type=CallType.HTTP,
                    current_state_id=state_id,
                    current_operation_id=operation_id,
                )
                return validate_archived_ssrf_request(url, archived)
            return validate_url_for_ssrf(url)
        except SSRFBlockedError as exc:
            raise RetrievalNotSentError.from_refusal(f"Azure AI Search endpoint blocked by SSRF validation: {exc}", exc) from exc
        except NetworkError as exc:
            raise RetrievalNotSentError.from_refusal(f"Azure AI Search endpoint DNS validation failed: {exc}", exc) from exc

    def _verify_not_sent(self, recorded: RetrievalNotSentError, *, session: CallModeSession, state_id: str) -> RetrievalError:
        """Repeat the live steps up to the one which failed in the source row, and record a different outcome."""
        try:
            self._safe_request(self._search_url)
            if recorded.cause == "token_unavailable":
                self._auth_headers()
        except RetrievalNotSentError as live:
            if live.cause == recorded.cause:
                return live
            session.record_row_mismatch(current_state_id=state_id)
            # The source row has another attempt only if it could retry its own failure.
            return RetrievalNotSentError(str(live), cause=live.cause, retryable=live.retryable and recorded.retryable)
        session.record_row_mismatch(current_state_id=state_id)
        return RetrievalError("The search could be sent now, but the source run has no request for it", retryable=False)

    def _verify_preflight_request(
        self,
        *,
        method: Literal["GET", "POST"],
        url: str,
        json_body: RawCallPayload | None,
        state_id: str | None,
        operation_id: str | None,
    ) -> str | None:
        """Bind a verify request to one source call before DNS or token acquisition."""
        session = self._call_mode_session
        if session is None or session.mode is not RunMode.VERIFY:
            return None
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname
        if hostname is None:
            raise RetrievalError("Azure AI Search verify request has no hostname", retryable=False)
        port = parsed.port or 443
        host_for_header = f"[{hostname}]" if ":" in hostname else hostname
        host_header = f"{host_for_header}:{port}" if port != 443 else host_for_header
        headers = {"Host": host_header}
        if method == "POST":
            headers["Content-Type"] = "application/json"
        if self._config.api_key is not None:
            headers["api-key"] = self._config.api_key
        request_data = HTTPCallRequest(
            method=method,
            url=fingerprint_url(url),
            headers=fingerprint_headers(headers),
            json=json_body.to_dict() if json_body is not None else None,
        ).to_dict()
        if self._config.use_managed_identity:
            evidence = session.preflight_verify_http_managed_identity(
                request_data=request_data,
                current_state_id=state_id,
                current_operation_id=operation_id,
            )
        else:
            evidence = session.preflight_verify_http_request(
                request_data=request_data,
                current_state_id=state_id,
                current_operation_id=operation_id,
            )
        archived_ip = evidence.request_data["resolved_ip"]
        if type(archived_ip) is not str:
            raise RetrievalError("Azure AI Search source request lacks an archived DNS pin", retryable=False)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        if parsed.fragment:
            path = f"{path}#{parsed.fragment}"
        archived_request = ReplaySSRFRequest(
            original_url=url,
            resolved_ip=archived_ip,
            host_header=host_header,
            port=port,
            path=path,
            scheme=parsed.scheme.lower(),
            bare_hostname=hostname,
        )
        try:
            validate_archived_ssrf_request(url, archived_request)
        except SSRFBlockedError as exc:
            raise RetrievalError(f"Azure AI Search source DNS pin blocked by SSRF validation: {exc}", retryable=False) from exc
        return evidence.source_call_id

    def search(
        self,
        query: str,
        top_k: int,
        min_score: float,
        *,
        state_id: str,
        token_id: str | None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
    ) -> list[RetrievalChunk]:
        chunks, skipped_items = self._execute_search(
            query, top_k, min_score=min_score, state_id=state_id, token_id=token_id, member_token=member_token, work_item=work_item
        )
        # The transform includes skipped-item evidence in its audited outcome.
        self.last_skipped_count = len(skipped_items)
        self.last_skipped_reasons = skipped_items
        return chunks

    def _execute_search(
        self,
        query: str,
        top_k: int,
        *,
        min_score: float,
        state_id: str,
        token_id: str | None,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
    ) -> _SearchAdmission:
        body = self._build_request_body(query, top_k)
        parse = ResponseParse(lambda response: self._parse_search_response(response, min_score))

        # Update per-call audit scoping on the shared client.
        self._http_client.update_call_context(state_id, token_id, member_token=member_token, work_item=work_item)

        try:
            try:
                verify_source_call_id = self._verify_preflight_request(
                    method="POST", url=self._search_url, json_body=RawCallPayload(body), state_id=state_id, operation_id=None
                )
                safe_request = self._safe_request(self._search_url, state_id=state_id)
            except SourceRequestNotSentError as unsent:
                recorded = RetrievalNotSentError.from_source_row(unsent)
                session = self._call_mode_session
                if session is None or session.mode is RunMode.REPLAY:
                    raise recorded from unsent
                raise self._verify_not_sent(recorded, session=session, state_id=state_id) from unsent

            auth_headers, known_sent_values = self._auth_headers()
            response, _final_hostname_url, _call = self._http_client.request_ssrf_safe(
                "POST",
                safe_request,
                response_classifier=parse.classify,
                headers=auth_headers,
                json=body,
                verify_source_call_id=verify_source_call_id if self._config.use_managed_identity else None,
                known_sent_values=known_sent_values,
            )

            status_code = response.status_code
            if status_code in (401, 403):
                raise RetrievalError(
                    f"Authentication failed for {self._config.endpoint} index {self._config.index!r}: HTTP {status_code}",
                    retryable=False,
                    status_code=status_code,
                )
            if status_code == 429:
                raise RetrievalError("Rate limited by Azure AI Search", retryable=True, status_code=429)
            if status_code >= 500:
                raise RetrievalError(f"Azure AI Search server error: HTTP {status_code}", retryable=True, status_code=status_code)
            if status_code >= 400:
                raise RetrievalError(f"Azure AI Search client error: HTTP {status_code}", retryable=False, status_code=status_code)
            if not 200 <= status_code < 300:
                raise RetrievalError(f"Unexpected Azure AI Search status: HTTP {status_code}", retryable=False, status_code=status_code)

            return parse(response)
        except InvalidCallRequest:
            raise RetrievalError("Search request cannot be serialized", retryable=False) from None
        except HTTPResponseBodyRefused as exc:
            if exc.response_payload.status_code == 429:
                raise RetrievalError("HTTP 429", retryable=True, status_code=429) from exc
            raise RetrievalError(str(exc), retryable=False, status_code=exc.response_payload.status_code) from exc
        except (MalformedResponseError, ResponseRefusedError, ResponseAdmissionError) as exc:
            raise RetrievalError(str(exc), retryable=False) from exc
        except (RetrievalError, InterruptedError):
            # Cancellation is an OSError subclass. Keep it visible to the engine's shutdown path.
            raise
        except SSRFBlockedError as exc:
            # The answer has a redirect target which the client refuses, although it does not follow it.
            raise RetrievalError(f"Azure AI Search answer refused: {exc}", retryable=False) from exc
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
            raise RetrievalError(f"Search request failed: {safe_http_error_text(str(exc))}", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise RetrievalError(f"HTTP error during search: {safe_http_error_text(str(exc))}", retryable=True) from exc
        except (ConnectionError, TimeoutError, OSError) as exc:
            raise RetrievalError(f"Search request failed: {exc}", retryable=True) from exc

    def _parse_search_response(self, response: httpx.Response, min_score: float) -> _SearchAdmission:
        parsed = parse_response_json(decode_response_text(response, media="json"), check_depth=True)
        if not isinstance(parsed, dict):
            raise MalformedResponseError(
                f"Azure AI Search response must be a JSON object, got {type(parsed).__name__}", reason=MalformedResponseReason.SEARCH_SHAPE
            )
        return self._parse_response(parsed, min_score)

    def _build_request_body(self, query: str, top_k: int) -> dict[str, Any]:
        body: dict[str, Any] = {"top": top_k}
        mode = self._config.search_mode

        if mode in ("keyword", "hybrid"):
            body["search"] = query
        if mode in ("vector", "hybrid"):
            body["vectorQueries"] = [
                {
                    "kind": "text",
                    "text": query,
                    "fields": self._config.vector_field,
                    "k": top_k,
                }
            ]
        if mode == "semantic":
            body["search"] = query
            body["queryType"] = "semantic"
            body["semanticConfiguration"] = self._config.semantic_config

        if self._config.select is not None:
            body["select"] = ",".join(self._config.select)
        if self._config.filter is not None:
            body["filter"] = self._config.filter

        return body

    @trust_boundary(
        tier=3,
        source="Azure AI Search /docs/search JSON response body (the result items and their per-item fields)",
        source_param="response_data",
        suppresses=("R1",),
        invariant="Raises MalformedResponseError for an invalid result array, non-finite score, or invalid chunk; retains the reason for each deliberately skipped item.",
        test_ref="tests/unit/plugins/infrastructure/clients/retrieval/test_azure_search.py::TestParseResponse::test_missing_value_key_raises",
        test_fingerprint="742e52c939f1da7eeff441a52573f77601cb3f2427a79f670f9616d6ec66643e",
    )
    def _parse_response(self, response_data: Mapping[str, object], min_score: float) -> _SearchAdmission:
        results = _search_results(response_data)
        chunks: list[RetrievalChunk] = []
        # Track items skipped at Tier 3 boundary — "record what we didn't get"
        skipped_items: list[dict[str, Any]] = []

        for item in results:
            # Tier 3 boundary: a non-object array member (string, number, null)
            # cannot be probed for fields. Record it as a skip rather than
            # crash the whole page on AttributeError — one garbage member must
            # not discard the valid results alongside it.
            if not isinstance(item, dict):
                skipped_items.append({"reason": "invalid_item_type", "type": type(item).__name__})
                continue

            content_field = self._config.content_field
            id_field = self._config.id_field
            item_id = item.get(id_field)

            # Semantic mode reads @search.rerankerScore; an item the ranker did
            # not score is a recorded skip, never ranked on its BM25 score.
            raw_score = item.get(self._score_key)
            if raw_score is None:
                skipped_items.append({"reason": "missing_score", **_skip_id(item_id)})
                continue

            # Tier 3 boundary: validate score type before arithmetic.
            # Azure returns JSON — score could be string, bool, list, etc.
            # bool check required because isinstance(True, int) is True in Python.
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                skipped_items.append({"reason": "invalid_score_type", **_skip_id(item_id), "type": type(raw_score).__name__})
                continue

            normalized_score = self._normalize_score(raw_score)
            if normalized_score < min_score:
                continue

            content = item.get(content_field)
            if content is None:
                skipped_items.append({"reason": "missing_content", **_skip_id(item_id)})
                continue
            if not isinstance(content, str):
                skipped_items.append({"reason": "invalid_content_type", **_skip_id(item_id), "type": type(content).__name__})
                continue
            if not content:
                skipped_items.append({"reason": "empty_content", **_skip_id(item_id)})
                continue

            source_id = item_id or item.get("@search.documentId")
            if source_id is None:
                # No identifier available — skip rather than fabricate "unknown".
                # "record what we didn't get": absence is captured by the count
                # gap between results returned and chunks emitted.
                skipped_items.append({"reason": "missing_id", "key_count": len(item)})
                continue

            # The embedding (vector_field) and Azure's @search.* annotations are
            # retrieval internals, not document metadata: copying them would put
            # a full embedding into every chunk and the row's sources output.
            metadata: dict[str, Any] = {
                k: str(v) if not isinstance(v, (str, int, float, bool, type(None), list, dict)) else v
                for k, v in item.items()
                if k not in (self._score_key, content_field, id_field, self._config.vector_field) and not k.startswith("@search.")
            }
            # Citation fields under provider-neutral names. A missing or
            # non-string value is omitted, never fabricated.
            for citation_key, field_name in (("source_name", self._config.title_field), ("source_link", self._config.url_field)):
                if field_name is not None:
                    citation_value = item.get(field_name)
                    if isinstance(citation_value, str) and citation_value:
                        metadata[citation_key] = citation_value

            try:
                chunks.append(
                    RetrievalChunk(
                        content=content,
                        score=normalized_score,
                        source_id=str(source_id),
                        metadata=metadata,
                    )
                )
            except ValueError as exc:
                raise MalformedResponseError(
                    "Azure AI Search returned an invalid chunk", reason=MalformedResponseReason.SEARCH_CHUNK
                ) from exc

        chunks.sort(key=lambda c: c.score, reverse=True)
        return _SearchAdmission(chunks, skipped_items)

    def _normalize_score(self, raw_score: float) -> float:
        try:
            finite = math.isfinite(raw_score)
        except OverflowError as exc:
            raise MalformedResponseError("Azure AI Search score exceeds float range", reason=MalformedResponseReason.SEARCH_SCORE) from exc
        if not finite:
            raise MalformedResponseError("Azure AI Search returned a non-finite score", reason=MalformedResponseReason.SEARCH_SCORE)
        min_val, max_val = self._score_range
        if max_val <= min_val:
            return 0.0
        normalized = (raw_score - min_val) / (max_val - min_val)
        return max(0.0, min(1.0, normalized))

    def runtime_preflight(self, *, operation_id: str, coordination_token: CoordinationToken) -> CollectionReadinessResult:
        """Count the index's documents as an audited call under an operation parent.

        Returns a result for 200 and 404 (the caller decides whether a missing
        or empty index is fatal); raises RetrievalError for everything else,
        retryable only for transport failures, 429 and 5xx.
        """
        from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient

        index_name = self._config.index
        count_url = f"{self._config.endpoint.rstrip('/')}/indexes/{index_name}/docs/$count?api-version={self._config.api_version}"
        verify_source_call_id = self._verify_preflight_request(
            method="GET", url=count_url, json_body=None, state_id=None, operation_id=operation_id
        )
        safe_request = self._safe_request(count_url, operation_id=operation_id)

        client = AuditedHTTPClient(
            post_effect=CallEffect.READS,
            execution=self._execution,
            state_id=None,
            run_id=self._run_id,
            telemetry_emit=self._telemetry_emit,
            timeout=10.0,
            # Each request hands over its own.
            known_sent_values=NO_KNOWN_SENT_VALUES,
            limiter=self._limiter,
            operation_id=operation_id,
            coordination_token=coordination_token,
            call_mode_session=self._call_mode_session,
            archived_auth_for_replay=(
                self._call_mode_session is not None and self._call_mode_session.mode is RunMode.REPLAY and self._config.use_managed_identity
            ),
            semantic_managed_identity_verify=(
                self._call_mode_session is not None and self._call_mode_session.mode is RunMode.VERIFY and self._config.use_managed_identity
            ),
        )

        def admit(candidate: httpx.Response) -> CollectionReadinessResult:
            try:
                count = int(decode_response_text(candidate, media="text").strip())
            except ValueError as exc:
                raise MalformedResponseError("Non-integer count", reason=MalformedResponseReason.SEARCH_COUNT) from exc
            if count < 0:
                raise MalformedResponseError("Negative count", reason=MalformedResponseReason.SEARCH_COUNT)
            return CollectionReadinessResult(
                collection=index_name,
                reachable=True,
                count=count,
                message=(f"Index '{index_name}' has {count} documents" if count > 0 else f"Index '{index_name}' is empty"),
            )

        parse = ResponseParse(admit)
        try:
            auth_headers, known_sent_values = self._auth_headers()
            response, _final_url, _call = client.get_ssrf_safe(
                safe_request,
                response_classifier=parse.classify,
                headers=auth_headers,
                verify_source_call_id=verify_source_call_id if self._config.use_managed_identity else None,
                known_sent_values=known_sent_values,
            )
        except HTTPResponseBodyRefused as exc:
            if exc.response_payload.status_code == 429:
                raise RetrievalError("HTTP 429", retryable=True, status_code=429) from exc
            raise RetrievalError(str(exc), retryable=False, status_code=exc.response_payload.status_code) from exc
        except SSRFBlockedError as exc:
            raise RetrievalError(f"Azure AI Search readiness answer refused: {exc}", retryable=False) from exc
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
            raise RetrievalError(f"Readiness probe failed: {safe_http_error_text(str(exc))}", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise RetrievalError(f"HTTP error during readiness probe: {safe_http_error_text(str(exc))}", retryable=True) from exc
        finally:
            client.close()

        status_code = response.status_code
        if status_code == 404:
            return CollectionReadinessResult(collection=index_name, reachable=True, count=None, message=f"Index '{index_name}' not found")
        if status_code in (401, 403):
            raise RetrievalError(
                f"Authentication failed for {self._config.endpoint} index {index_name!r}: HTTP {status_code}",
                retryable=False,
                status_code=status_code,
            )
        if status_code == 429 or status_code >= 500:
            raise RetrievalError(f"Azure AI Search readiness probe: HTTP {status_code}", retryable=True, status_code=status_code)
        if status_code >= 400:
            raise RetrievalError(f"Azure AI Search readiness probe: HTTP {status_code}", retryable=False, status_code=status_code)
        if not 200 <= status_code < 300:
            raise RetrievalError(
                f"Unexpected Azure AI Search readiness probe status: HTTP {status_code}", retryable=False, status_code=status_code
            )
        try:
            return parse(response)
        except (ResponseRefusedError, ResponseAdmissionError) as exc:
            raise RetrievalError(str(exc), retryable=False) from exc
        except MalformedResponseError:
            return CollectionReadinessResult(
                collection=index_name, reachable=True, count=None, message=f"Index '{index_name}' returned an invalid $count body"
            )

    def close(self) -> None:
        """Release the shared HTTP client and its connection pool."""
        try:
            self._http_client.close()
        finally:
            credential = self._managed_identity_credential
            self._managed_identity_credential = None
            if credential is not None:
                credential.close()
