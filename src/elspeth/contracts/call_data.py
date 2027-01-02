"""Frozen dataclasses for LLM and HTTP call audit data.

Replaces loose ``dict[str, Any]`` at 23+ construction sites with typed,
immutable value objects that produce hash-stable dicts via ``to_dict()``.
Follows the ``TokenUsage`` precedent (commit dffe74a6).

Trust-tier notes
----------------
* Construction — used by our code (Tier 1/2).
* ``to_dict()`` — serialization boundary, produces identical dicts to
  the old inline dict construction for hash stability.
* ``raw_response`` on ``LLMCallResponse`` is intentionally ``dict[str, Any]``
  because it's Tier 3 SDK data that varies across providers/versions.

Deep immutability
-----------------
All mutable containers (``dict``, ``list``) are converted to immutable
equivalents (``MappingProxyType``, ``tuple``) in ``__post_init__``.
``to_dict()`` methods convert back to plain ``dict``/``list`` for wire
format stability.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, Protocol, cast, get_args, runtime_checkable

from elspeth.contracts.composer_llm_audit import ComposerLLMProviderCostSource
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, LimiterWaitInterrupted
from elspeth.contracts.freeze import deep_freeze, deep_thaw, freeze_fields, require_int
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.http_policy import HTTP_FAILURE_CODES, DNSFailureKind, HTTPFailureCode, SSRFRefusalKind
from elspeth.contracts.malformed_response import (
    CAUSE_TOKEN,
    HTTP_BODY_POLICY_CODES,
    MalformedResponseError,
    MalformedResponseReason,
    ResponseReason,
    ResponseRefusedError,
    ResponseRefusedReason,
    ServiceReportedFailureError,
    ServiceReportedFailureReason,
    response_error_type,
)
from elspeth.contracts.payload_store import IntegrityError
from elspeth.contracts.token_usage import TokenUsage

# ---------------------------------------------------------------------------
# Call payload protocol — satisfied by all 6 DTOs via structural subtyping
# ---------------------------------------------------------------------------


@runtime_checkable
class CallPayload(Protocol):
    """Protocol for typed external call payload data.

    All frozen call-data dataclasses (LLMCallRequest, HTTPCallResponse, etc.)
    satisfy this protocol structurally — no explicit inheritance needed.
    ``RawCallPayload`` wraps pre-serialized dicts from ``PluginContext``.
    """

    def to_dict(self) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class RawCallPayload:
    """Wrapper for pre-serialized call payload dicts from PluginContext.

    ``to_dict()`` returns a shallow copy to prevent callers from mutating
    the internal dict through the returned reference.
    """

    data: Mapping[str, Any]

    def __post_init__(self) -> None:
        freeze_fields(self, "data")

    def to_dict(self) -> dict[str, Any]:
        return {k: deep_thaw(v) for k, v in self.data.items()}


# ---------------------------------------------------------------------------
# LLM call data
# ---------------------------------------------------------------------------

# The output-budget parameter has two wire names: ``max_tokens`` and its
# successor ``max_completion_tokens``, which reasoning deployments require and
# which also counts reasoning tokens. The request records whichever name was
# sent, so both are reserved.
_LLM_MAX_TOKENS_PARAMS = frozenset({"max_tokens", "max_completion_tokens"})

_LLM_REQUEST_RESERVED_KEYS = frozenset({"model", "messages", "temperature", "provider"}) | _LLM_MAX_TOKENS_PARAMS


def _require_non_empty_str(value: object, field_name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{field_name} must be str, got {type(value).__name__}: {value!r}")
    if not value.strip():
        raise ValueError(f"{field_name} must be non-empty")
    return value


def _require_str(value: object, field_name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{field_name} must be str, got {type(value).__name__}: {value!r}")
    return value


def _require_finite_number(value: object, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{field_name} must be int or float, got {type(value).__name__}: {value!r}")
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be finite, got {value!r}")


def _require_mapping(value: object, field_name: str) -> None:
    if not isinstance(value, Mapping):
        raise TypeError(f"{field_name} must be a mapping, got {type(value).__name__}: {value!r}")


def _require_string_mapping(value: object, field_name: str) -> None:
    _require_mapping(value, field_name)
    assert isinstance(value, Mapping)
    for key, item in value.items():
        if type(key) is not str:
            raise TypeError(f"{field_name} key must be str, got {type(key).__name__}: {key!r}")
        if type(item) is not str:
            raise TypeError(f"{field_name}[{key!r}] must be str, got {type(item).__name__}: {item!r}")


def _require_message_sequence(value: object) -> None:
    if isinstance(value, str | bytes | bytearray) or not isinstance(value, Sequence):
        raise TypeError(f"messages must be a sequence of mappings, got {type(value).__name__}: {value!r}")


def _require_messages_tuple(value: object) -> None:
    if type(value) is not tuple:
        raise TypeError(f"messages must be tuple[Mapping[str, Any], ...], got {type(value).__name__}: {value!r}")
    for idx, message in enumerate(value):
        _require_mapping(message, f"messages[{idx}]")
        assert isinstance(message, Mapping)
        for key in message:
            if type(key) is not str:
                raise TypeError(f"messages[{idx}] key must be str, got {type(key).__name__}: {key!r}")


def _require_http_status_code(value: object, field_name: str, *, optional: bool = False) -> None:
    require_int(value, field_name, optional=optional, min_value=100)
    # require_int already proved value is int (or permitted None) — cast()
    # records that proof for the type checker without a redundant runtime
    # re-check of the first-party Tier-1 validation guarantee.
    checked = cast("int | None", value)
    if checked is not None and checked > 999:
        raise ValueError(f"{field_name} must be <= 999, got {checked!r}")


@dataclass(frozen=True, slots=True)
class LLMCallRequest:
    """Audit record for an outbound LLM API request."""

    model: str
    messages: Sequence[Mapping[str, Any]]
    # None = the request carried no temperature (provider default). Recorded
    # as absent, never as 0.0: the audit trail must not claim a value that
    # was not sent.
    temperature: float | None
    provider: str
    max_tokens: int | None = None
    # Wire name max_tokens was sent under (see _LLM_MAX_TOKENS_PARAMS).
    max_tokens_param: str = "max_tokens"
    extra_kwargs: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        _require_non_empty_str(self.model, "model")
        _require_message_sequence(self.messages)
        if self.temperature is not None:
            _require_finite_number(self.temperature, "temperature")
        _require_non_empty_str(self.provider, "provider")
        require_int(self.max_tokens, "max_tokens", optional=True, min_value=0)
        if self.max_tokens_param not in _LLM_MAX_TOKENS_PARAMS:
            raise ValueError(f"max_tokens_param must be one of {sorted(_LLM_MAX_TOKENS_PARAMS)}, got {self.max_tokens_param!r}")
        # Always deep-freeze inner message dicts — a pre-built tuple may
        # still contain mutable inner dicts (e.g. tuple([{"role": "user"}])).
        object.__setattr__(
            self,
            "messages",
            tuple(deep_freeze(m) for m in self.messages),
        )
        freeze_fields(self, "extra_kwargs")
        _require_messages_tuple(self.messages)
        _require_mapping(self.extra_kwargs, "extra_kwargs")
        if collisions := (_LLM_REQUEST_RESERVED_KEYS & self.extra_kwargs.keys()):
            msg = f"extra_kwargs contains reserved key(s) that would overwrite audit fields: {collisions}"
            raise ValueError(msg)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to audit-trail dict.

        Conditionally omits ``temperature`` and ``max_tokens`` when None,
        records ``max_tokens`` under the wire name it was sent with, and
        spreads ``extra_kwargs`` to match the old ``**kwargs`` pattern.
        """
        d: dict[str, Any] = {
            "model": self.model,
            "messages": [deep_thaw(m) for m in self.messages],
        }
        if self.temperature is not None:
            d["temperature"] = self.temperature
        d["provider"] = self.provider
        d.update(deep_thaw(self.extra_kwargs))
        if self.max_tokens is not None:
            d[self.max_tokens_param] = self.max_tokens
        return d


def _require_llm_pricing(
    pricing_model: str | None, provider_cost: float | None, provider_cost_source: ComposerLLMProviderCostSource
) -> None:
    if pricing_model is not None:
        _require_non_empty_str(pricing_model, "pricing_model")
        if not pricing_model.strip():
            raise ValueError("pricing_model must not be blank")
    if provider_cost_source not in get_args(ComposerLLMProviderCostSource):
        raise ValueError("provider_cost_source is not recognized")
    if provider_cost is not None:
        _require_finite_number(provider_cost, "provider_cost")
        if provider_cost < 0:
            raise ValueError("provider_cost must be nonnegative")
    if (provider_cost is None) != (provider_cost_source == "not_available"):
        raise ValueError("provider_cost and provider_cost_source must agree on availability")


@dataclass(frozen=True, slots=True)
class LLMCallResponse:
    """Audit record for an LLM API response."""

    content: str
    model: str
    usage: TokenUsage
    raw_response: Mapping[str, Any]
    pricing_model: str | None = None
    provider_cost: float | None = None
    provider_cost_source: ComposerLLMProviderCostSource = "not_available"

    def __post_init__(self) -> None:
        freeze_fields(self, "raw_response")
        _require_str(self.content, "content")
        _require_non_empty_str(self.model, "model")
        if type(self.usage) is not TokenUsage:
            raise TypeError(f"usage must be TokenUsage, got {type(self.usage).__name__}: {self.usage!r}")
        _require_mapping(self.raw_response, "raw_response")
        _require_llm_pricing(self.pricing_model, self.provider_cost, self.provider_cost_source)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to audit-trail dict.

        Calls ``self.usage.to_dict()`` for the usage field.
        """
        return {
            "content": self.content,
            "model": self.model,
            "usage": self.usage.to_dict(),
            "raw_response": deep_thaw(self.raw_response),
            "pricing_model": self.pricing_model,
            "provider_cost": self.provider_cost,
            "provider_cost_source": self.provider_cost_source,
        }


ModelRefusal = Literal["key_refused", "no_credit"]
LLMErrorCategory = Literal[
    ModelRefusal,
    "rate_limit",
    "content_policy",
    "context_length",
    "server",
    "network",
    "client",
    "unknown",
    "response_processing",
]


def _checked_limiter_refusal(payload: CallPayload) -> LimiterWaitExceeded:
    try:
        return LimiterWaitExceeded.from_audit_dict(payload.to_dict())
    except AuditIntegrityError as exc:
        raise ValueError("Invalid limiter refusal evidence") from exc


@dataclass(frozen=True, slots=True)
class LLMCallError:
    """Audit record for an LLM API error."""

    type: str
    message: str
    retryable: bool
    pricing_model: str | None = None
    provider_cost: float | None = None
    provider_cost_source: ComposerLLMProviderCostSource = "not_available"
    category: LLMErrorCategory | None = None
    service: str | None = None
    refusal_category: str | None = None
    wait_budget_seconds: float | None = None
    request_sent: bool | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.type, "LLMCallError.type")
        _require_non_empty_str(self.message, "LLMCallError.message")
        if type(self.retryable) is not bool:
            raise TypeError(f"LLMCallError.retryable must be bool, got {type(self.retryable).__name__}: {self.retryable!r}")
        _require_llm_pricing(self.pricing_model, self.provider_cost, self.provider_cost_source)
        if self.category is not None and self.category not in get_args(LLMErrorCategory):
            raise ValueError(f"LLMCallError.category is not recognized: {self.category!r}")
        if self.type == InvalidHTTPHeaderValue.__name__:
            if (
                self.message != InvalidHTTPHeaderValue.message
                or self.request_sent is not False
                or self.retryable
                or self.category != "client"
                or self.service is not None
                or self.refusal_category is not None
                or self.wait_budget_seconds is not None
                or self.pricing_model is not None
                or self.provider_cost is not None
            ):
                raise ValueError("Invalid LLM header refusal evidence")
            return
        if self.type == "InterruptedError" and self.request_sent is False:
            if (
                self.message != LimiterWaitInterrupted.message
                or self.retryable
                or self.category is not None
                or self.service is not None
                or self.refusal_category is not None
                or self.wait_budget_seconds is not None
                or self.pricing_model is not None
                or self.provider_cost is not None
            ):
                raise ValueError("Invalid LLM limiter interruption evidence")
            return
        if self.type == LimiterWaitExceeded.__name__ or any(
            value is not None for value in (self.service, self.refusal_category, self.wait_budget_seconds, self.request_sent)
        ):
            self.to_limiter_refusal()

    @classmethod
    def invalid_header(cls) -> LLMCallError:
        return cls(
            type=InvalidHTTPHeaderValue.__name__,
            message=InvalidHTTPHeaderValue.message,
            category="client",
            retryable=False,
            request_sent=False,
        )

    @classmethod
    def interrupted_before_send(cls) -> LLMCallError:
        return cls(type="InterruptedError", message=LimiterWaitInterrupted.message, retryable=False, request_sent=False)

    @classmethod
    def from_limiter_refusal(cls, exc: LimiterWaitExceeded) -> LLMCallError:
        return cls(
            type=type(exc).__name__,
            message=str(exc),
            retryable=False,
            service=exc.service,
            refusal_category=exc.refusal_category,
            wait_budget_seconds=exc.wait_budget_seconds,
            request_sent=exc.request_sent,
        )

    def to_limiter_refusal(self) -> LimiterWaitExceeded:
        return _checked_limiter_refusal(self)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to audit-trail dict.

        All fields always present (retryable is never optional).
        """
        return {
            "type": self.type,
            "message": self.message,
            "retryable": self.retryable,
            "pricing_model": self.pricing_model,
            "provider_cost": self.provider_cost,
            "provider_cost_source": self.provider_cost_source,
            **({"category": self.category} if self.category is not None else {}),
            **(
                {
                    "service": self.service,
                    "refusal_category": self.refusal_category,
                    "wait_budget_seconds": self.wait_budget_seconds,
                }
                if self.refusal_category is not None
                else {}
            ),
            **({"request_sent": self.request_sent} if self.request_sent is not None else {}),
        }


# ---------------------------------------------------------------------------
# HTTP call data
# ---------------------------------------------------------------------------


def encode_urlencoded_form(form: Sequence[tuple[str, str]]) -> bytes:
    """Encode ordered form fields for both the wire request and audit digest."""
    if not form:
        raise ValueError("form must contain at least one field")
    for pair in form:
        if type(pair) is not tuple or len(pair) != 2 or type(pair[0]) is not str or type(pair[1]) is not str or not pair[0]:
            raise ValueError("form fields must be nonempty names paired with string values")
    return urllib.parse.urlencode(form).encode("ascii")


_SHA256_HEX = re.compile(r"[0-9a-f]{64}\Z")


def _multipart_header_text(value: str, *, field_name: str) -> str:
    if type(value) is not str or not value or len(value) > 200 or any(ord(char) < 32 or ord(char) > 126 for char in value):
        raise ValueError(f"multipart {field_name} must be 1-200 printable ASCII characters")
    return value


@dataclass(frozen=True, slots=True)
class MultipartPart:
    """One ordered text field or one content-addressed file field."""

    name: str
    value: str | None = None
    blob_ref: str | None = None
    filename: str | None = None
    content_type: str | None = None

    def __post_init__(self) -> None:
        _multipart_header_text(self.name, field_name="name")
        if (self.value is None) == (self.blob_ref is None):
            raise ValueError("multipart part needs exactly one of value or blob_ref")
        if self.value is not None:
            if type(self.value) is not str or self.filename is not None or self.content_type is not None:
                raise ValueError("multipart text part must contain only a string value")
            return
        if type(self.blob_ref) is not str or _SHA256_HEX.fullmatch(self.blob_ref) is None:
            raise ValueError("multipart blob_ref must be a lowercase SHA-256 hash")
        if self.filename is None or self.content_type is None:
            raise ValueError("multipart blob part requires filename and content_type")
        _multipart_header_text(self.filename, field_name="filename")
        if "/" in self.filename or "\\" in self.filename:
            raise ValueError("multipart filename must not contain path separators")
        _multipart_header_text(self.content_type, field_name="content_type")
        if "/" not in self.content_type:
            raise ValueError("multipart content_type must be a MIME type")

    def to_dict(self) -> dict[str, str]:
        if self.value is not None:
            return {"name": self.name, "value": self.value}
        if self.blob_ref is None or self.filename is None or self.content_type is None:
            raise ValueError("multipart blob part is incomplete")
        return {"name": self.name, "blob_ref": self.blob_ref, "filename": self.filename, "content_type": self.content_type}


@dataclass(frozen=True, slots=True)
class MultipartMetadata:
    """Versioned manifest and digest for exact multipart wire bytes."""

    parts: tuple[MultipartPart, ...]
    boundary: str
    body_sha256: str
    body_size: int

    def __post_init__(self) -> None:
        if not 1 <= len(self.parts) <= 256 or any(type(part) is not MultipartPart for part in self.parts):
            raise ValueError("multipart metadata needs 1 to 256 typed parts")
        if type(self.boundary) is not str or re.fullmatch(r"elspeth-[0-9a-f]{32}", self.boundary) is None:
            raise ValueError("multipart metadata has invalid boundary")
        if type(self.body_sha256) is not str or _SHA256_HEX.fullmatch(self.body_sha256) is None:
            raise ValueError("multipart metadata has invalid body hash")
        require_int(self.body_size, "body_size", min_value=1)
        if sum(len(part.value) for part in self.parts if part.value is not None) > self.body_size:
            raise ValueError("multipart text exceeds body size")

    @property
    def content_type(self) -> str:
        return f"multipart/form-data; boundary={self.boundary}"


def _multipart_boundary(parts: tuple[MultipartPart, ...]) -> str:
    manifest = json.dumps([part.to_dict() for part in parts], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "elspeth-" + hashlib.sha256(manifest).hexdigest()[:32]


def _multipart_prefix(part: MultipartPart, boundary: str) -> bytes:
    name = part.name.replace("\\", "\\\\").replace('"', '\\"')
    disposition = f'Content-Disposition: form-data; name="{name}"'
    if part.blob_ref is not None:
        if part.filename is None:
            raise ValueError("multipart blob part is incomplete")
        filename = part.filename.replace("\\", "\\\\").replace('"', '\\"')
        disposition += f'; filename="{filename}"'
    headers = f"--{boundary}\r\n{disposition}\r\n"
    if part.content_type is not None:
        headers += f"Content-Type: {part.content_type}\r\n"
    return (headers + "\r\n").encode("ascii")


def multipart_min_body_size(parts: tuple[MultipartPart, ...], *, max_body_bytes: int) -> int:
    """Exact framing and text size, before any file part is read."""
    if not 1 <= len(parts) <= 256 or any(type(part) is not MultipartPart for part in parts):
        raise ValueError("multipart form needs 1 to 256 typed parts")
    if max_body_bytes <= 0:
        raise ValueError("max_body_bytes must be positive")
    text_chars = sum(len(part.value) for part in parts if part.value is not None)
    if text_chars > max_body_bytes:
        raise ValueError("multipart text exceeds max_body_bytes")
    boundary = _multipart_boundary(parts)
    size = len(f"--{boundary}--\r\n".encode("ascii"))
    for part in parts:
        size += len(_multipart_prefix(part, boundary)) + 2
        if part.value is not None:
            size += len(part.value.encode("utf-8"))
        if size > max_body_bytes:
            raise ValueError("multipart body exceeds max_body_bytes")
    return size


def encode_multipart_form(
    parts: tuple[MultipartPart, ...], blobs: Mapping[str, bytes], *, max_body_bytes: int
) -> tuple[bytes, MultipartMetadata]:
    """Encode ordered parts with a reproducible boundary and a hard byte cap."""
    multipart_min_body_size(parts, max_body_bytes=max_body_bytes)
    boundary = _multipart_boundary(parts)
    boundary_bytes = boundary.encode("ascii")
    body = bytearray()

    def append(chunk: bytes) -> None:
        if len(body) + len(chunk) > max_body_bytes:
            raise ValueError("multipart body exceeds max_body_bytes")
        body.extend(chunk)

    for part in parts:
        if part.value is not None:
            content = part.value.encode("utf-8")
        else:
            if part.blob_ref is None or part.filename is None or part.content_type is None:
                raise ValueError("multipart blob part is incomplete")
            content = blobs[part.blob_ref]
            if type(content) is not bytes or hashlib.sha256(content).hexdigest() != part.blob_ref:
                raise IntegrityError("Multipart blob bytes do not match the declared reference")
        if b"--" + boundary_bytes in content:
            raise ValueError("multipart content contains the generated boundary")
        append(_multipart_prefix(part, boundary))
        append(content)
        append(b"\r\n")
    append(b"--" + boundary_bytes + b"--\r\n")
    encoded = bytes(body)
    return encoded, MultipartMetadata(
        parts=parts, boundary=boundary, body_sha256=hashlib.sha256(encoded).hexdigest(), body_size=len(encoded)
    )


def validate_multipart_form(body: bytes, metadata: MultipartMetadata) -> None:
    """Prove the audited manifest describes every byte sent by the HTTP client."""
    if type(body) is not bytes or len(body) != metadata.body_size or hashlib.sha256(body).hexdigest() != metadata.body_sha256:
        raise ValueError("multipart body size or hash does not match metadata")
    if metadata.boundary != _multipart_boundary(metadata.parts):
        raise ValueError("multipart boundary does not match manifest")
    cursor = 0
    marker = b"\r\n--" + metadata.boundary.encode("ascii")
    for part in metadata.parts:
        prefix = _multipart_prefix(part, metadata.boundary)
        if not body.startswith(prefix, cursor):
            raise ValueError("multipart body headers do not match manifest")
        cursor += len(prefix)
        if part.value is not None:
            content = part.value.encode("utf-8")
            if not body.startswith(content, cursor):
                raise ValueError("multipart text value does not match manifest")
            cursor += len(content)
        else:
            if part.blob_ref is None:
                raise ValueError("multipart blob part is incomplete")
            end = body.find(marker, cursor)
            if end < 0 or hashlib.sha256(body[cursor:end]).hexdigest() != part.blob_ref:
                raise ValueError("multipart file bytes do not match manifest")
            cursor = end
        if not body.startswith(b"\r\n", cursor):
            raise ValueError("multipart part is missing its terminator")
        cursor += 2
    if body[cursor:] != f"--{metadata.boundary}--\r\n".encode("ascii"):
        raise ValueError("multipart closing boundary does not match manifest")


@dataclass(frozen=True, slots=True)
class HTTPCallRequest:
    """Audit record for an outbound HTTP request.

    Handles three request shapes:

    * **Standard** (``resolved_ip`` is None): includes json/params by method.
    * **SSRF-safe** (``resolved_ip`` set, no hop): includes resolved_ip.
    * **Redirect hop** (``hop_number`` set): includes hop tracking fields.
      Successful hops include ``resolved_ip``; blocked pre-validation hops
      record ``redirect_from`` without fabricating a resolved IP.
    * **Audit-only metadata** (``audit_metadata`` set): includes request-linked
      provenance that was not sent over the wire.
    """

    method: str
    url: str
    headers: Mapping[str, str]
    json: Mapping[str, Any] | None = None
    form: tuple[tuple[str, str], ...] | None = None
    multipart: MultipartMetadata | None = None
    params: Mapping[str, Any] | None = None
    audit_metadata: Mapping[str, Any] | None = None
    resolved_ip: str | None = None
    hop_number: int | None = None
    redirect_from: str | None = None

    def __post_init__(self) -> None:
        freeze_fields(self, "headers", "json", "form", "params", "audit_metadata")
        method = _require_non_empty_str(self.method, "method")
        if method.upper() != method:
            raise ValueError(f"method must be uppercase, got {method!r}")
        _require_non_empty_str(self.url, "url")
        _require_string_mapping(self.headers, "headers")
        if self.form is not None:
            if method != "POST" or self.json is not None or self.multipart is not None:
                raise ValueError("form requires POST without a JSON body")
            encode_urlencoded_form(self.form)
        if self.multipart is not None and (method != "POST" or self.json is not None or self.form is not None):
            raise ValueError("multipart requires POST without another body")
        require_int(self.hop_number, "hop_number", optional=True, min_value=1)
        if self.resolved_ip is not None:
            _require_non_empty_str(self.resolved_ip, "resolved_ip")
        if self.redirect_from is not None:
            _require_non_empty_str(self.redirect_from, "redirect_from")
        if self.hop_number is not None and self.resolved_ip is None and self.redirect_from is None:
            msg = "hop_number without resolved_ip requires redirect_from for blocked redirect attempts"
            raise ValueError(msg)
        if self.redirect_from is not None and self.hop_number is None:
            msg = "redirect_from requires hop_number"
            raise ValueError(msg)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to audit-trail dict.

        SSRF fields (resolved_ip, hop_number, redirect_from) are additive —
        they never suppress other fields.  json/params are serialized for
        all request shapes using hash-stability rules: POST always emits
        json (even None), GET always emits params (even None), other
        methods emit when non-None.
        """
        d: dict[str, Any] = {"method": self.method, "url": self.url}
        if self.resolved_ip is not None:
            d["resolved_ip"] = self.resolved_ip
        if self.hop_number is not None:
            d["hop_number"] = self.hop_number
        if self.redirect_from is not None:
            d["redirect_from"] = self.redirect_from
        d["headers"] = dict(self.headers)
        # POST always emits json (even None) and GET always emits params
        # (even None) for hash stability with existing audit records.
        # All other methods emit json/params when non-None — no silent drops.
        if self.json is not None or self.method == "POST":
            d["json"] = deep_thaw(self.json) if self.json is not None else None
        if self.form is not None:
            d["form"] = deep_thaw(self.form)
            d["body_encoding"] = "urlencoded-v1"
            d["body_sha256"] = hashlib.sha256(encode_urlencoded_form(self.form)).hexdigest()
        if self.multipart is not None:
            d["multipart"] = [part.to_dict() for part in self.multipart.parts]
            d["body_encoding"] = "multipart-v1"
            d["body_sha256"] = self.multipart.body_sha256
            d["body_size"] = self.multipart.body_size
            d["body_boundary"] = self.multipart.boundary
        if self.params is not None or self.method == "GET":
            d["params"] = deep_thaw(self.params) if self.params is not None else None
        if self.audit_metadata is not None:
            d["audit_metadata"] = deep_thaw(self.audit_metadata)
        return d


@dataclass(frozen=True, slots=True)
class HTTPResponseTransport:
    """Exact observable HTTP response needed to reconstruct an ``httpx.Response``.

    This is present only when the response can be retained without bypassing
    the audit redaction policy. An absent transport means replay must fail
    closed, even when the parsed response body is available.
    """

    body_b64: str
    headers: tuple[tuple[str, str], ...]
    request_url: str
    logical_url: str | None = None
    redirect_hops: tuple[HTTPRedirectReplayHop, ...] = ()

    def __post_init__(self) -> None:
        _require_str(self.body_b64, "HTTPResponseTransport.body_b64")
        _require_non_empty_str(self.request_url, "HTTPResponseTransport.request_url")
        if self.logical_url is not None:
            _require_non_empty_str(self.logical_url, "HTTPResponseTransport.logical_url")
        if type(self.headers) is not tuple:
            raise TypeError("HTTPResponseTransport.headers must be a tuple")
        for name, value in self.headers:
            _require_non_empty_str(name, "HTTPResponseTransport.header name")
            _require_str(value, "HTTPResponseTransport.header value")
        if type(self.redirect_hops) is not tuple or any(type(hop) is not HTTPRedirectReplayHop for hop in self.redirect_hops):
            raise TypeError("HTTPResponseTransport.redirect_hops must contain HTTPRedirectReplayHop values")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "body_b64": self.body_b64,
            "headers": [[name, value] for name, value in self.headers],
            "request_url": self.request_url,
        }
        if self.logical_url is not None:
            result["logical_url"] = self.logical_url
        if self.redirect_hops:
            result["redirect_hops"] = [hop.to_dict() for hop in self.redirect_hops]
        return result


@dataclass(frozen=True, slots=True)
class HTTPDecodedBodyEvidence:
    """Exact bounded decoded bytes, independent of URL/header replay safety."""

    body_b64: str
    decoded_size: int
    complete: bool
    incomplete_reason: HTTPFailureCode | None = None

    def __post_init__(self) -> None:
        _require_str(self.body_b64, "HTTPDecodedBodyEvidence.body_b64")
        require_int(self.decoded_size, "HTTPDecodedBodyEvidence.decoded_size", min_value=0)
        if type(self.complete) is not bool:
            raise TypeError("HTTPDecodedBodyEvidence.complete must be bool")
        if self.complete and self.incomplete_reason is not None:
            raise ValueError("Complete decoded evidence cannot have an incomplete reason")
        if not self.complete and (self.incomplete_reason not in HTTP_FAILURE_CODES or self.incomplete_reason == "limiter_wait_exceeded"):
            raise ValueError("Incomplete decoded evidence requires a closed reason")
        try:
            decoded = base64.b64decode(self.body_b64, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("Decoded evidence has invalid base64") from None
        if len(decoded) != self.decoded_size or base64.b64encode(decoded).decode("ascii") != self.body_b64:
            raise ValueError("Decoded evidence has inconsistent bytes")

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"body_b64": self.body_b64, "decoded_size": self.decoded_size, "complete": self.complete}
        if self.incomplete_reason is not None:
            result["incomplete_reason"] = self.incomplete_reason
        return result


@dataclass(frozen=True, slots=True)
class HTTPCallResponse:
    """Audit record for an HTTP response.

    Redirect hop responses omit ``body_size`` and ``body`` (only
    ``status_code`` and ``headers`` are meaningful for intermediate hops).
    """

    status_code: int
    headers: Mapping[str, str]
    body_size: int | None = None
    body: Mapping[str, Any] | tuple[Any, ...] | str | None = None
    redirect_count: int = 0
    transport: HTTPResponseTransport | None = None
    decoded_body: HTTPDecodedBodyEvidence | None = None

    def __post_init__(self) -> None:
        _require_http_status_code(self.status_code, "status_code")
        require_int(self.body_size, "body_size", optional=True, min_value=0)
        require_int(self.redirect_count, "redirect_count", min_value=0)
        if self.body is not None and self.body_size is None:
            raise ValueError(
                "HTTPCallResponse.body requires body_size — without it, "
                "to_dict() silently drops body from the audit record. "
                "Set body_size=len(content) or omit body for redirect hops."
            )
        if self.transport is not None and not isinstance(self.transport, HTTPResponseTransport):
            raise TypeError("HTTPCallResponse.transport must be HTTPResponseTransport")
        if self.decoded_body is not None and not isinstance(self.decoded_body, HTTPDecodedBodyEvidence):
            raise TypeError("HTTPCallResponse.decoded_body must be HTTPDecodedBodyEvidence")
        freeze_fields(self, "headers", "body")

    def to_dict(self) -> dict[str, Any]:
        """Serialize to audit-trail dict.

        Includes ``body_size``/``body`` when ``body_size`` is not None.
        Includes ``redirect_count`` when > 0.
        """
        d: dict[str, Any] = {
            "status_code": self.status_code,
            "headers": dict(self.headers),
        }
        if self.body_size is not None:
            d["body_size"] = self.body_size
            if type(self.body) in (MappingProxyType, dict, tuple):
                d["body"] = deep_thaw(self.body)
            else:
                d["body"] = self.body
        if self.redirect_count > 0:
            d["redirect_count"] = self.redirect_count
        if self.transport is not None:
            d["transport"] = self.transport.to_dict()
        if self.decoded_body is not None:
            d["decoded_body"] = self.decoded_body.to_dict()
        return d


@dataclass(frozen=True, slots=True)
class HTTPRedirectReplayHop:
    """A redirect request with its response, or the failure which ended the chain."""

    request: HTTPCallRequest
    response: HTTPCallResponse | None = None
    error: HTTPCallError | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.request, HTTPCallRequest):
            raise TypeError("HTTPRedirectReplayHop requires an HTTP request")
        if self.response is None and isinstance(self.error, HTTPCallError):
            if self.error.refused_body_size is None and (self.error.status_code is not None or self.error.reason is not None):
                raise ValueError("HTTPRedirectReplayHop failure cannot describe a response")
        elif self.error is not None or not isinstance(self.response, HTTPCallResponse):
            raise TypeError("HTTPRedirectReplayHop requires exactly one HTTP response or failure")

    def to_dict(self) -> dict[str, Any]:
        if self.error is not None:
            return {"request": self.request.to_dict(), "error": self.error.to_dict()}
        assert self.response is not None
        return {"request": self.request.to_dict(), "response": self.response.to_dict()}


_URL_REFUSAL_KINDS = frozenset((*get_args(SSRFRefusalKind), *get_args(DNSFailureKind)))
_CLASSIFIED_HTTP_ERRORS = frozenset((MalformedResponseError.__name__, ResponseRefusedError.__name__, ServiceReportedFailureError.__name__))


@dataclass(frozen=True, slots=True)
class HTTPCallError:
    """Audit record for an HTTP error.

    Network errors (timeout, connection refused) omit ``status_code``.
    HTTP errors (4xx/5xx) include ``status_code``.
    A refused redirect target includes ``url_refusal``, the check which refused it.
    A body refused while it was read includes ``refused_body_size``, the bytes counted
    until then, and ``body_limit`` if it exceeded a size limit.
    """

    interruption_messages = (LimiterWaitInterrupted.message, "SessionStoreWaitEnded", "SessionOperationFenceLost")
    type: str
    message: str
    status_code: int | None = None
    refusal_category: str | None = None
    wait_budget_seconds: float | None = None
    request_sent: bool | None = None
    reason: ResponseReason | None = None
    cause: str | None = None
    service: str | None = None
    url_refusal: SSRFRefusalKind | DNSFailureKind | None = None
    refused_body_size: int | None = None
    body_limit: int | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.type, "HTTPCallError.type")
        _require_non_empty_str(self.message, "HTTPCallError.message")
        _require_http_status_code(self.status_code, "status_code", optional=True)
        if self.type == "HTTPPolicyError" and self.message not in HTTP_FAILURE_CODES:
            raise ValueError("HTTP policy error requires a closed failure code")
        # The transport carrier is never the audit classification. A response
        # failure identifies its owner even when no downstream parser ran.
        if (
            self.type == "HTTPResponseBodyRefused"
            or (self.type == "HTTPPolicyError" and self.message in HTTP_BODY_POLICY_CODES.values())
            or (self.type in _CLASSIFIED_HTTP_ERRORS and (self.reason is None or self.reason is MalformedResponseReason.CLASSIFIER_FAILED))
        ):
            raise ValueError("HTTP response failure requires a classified reason")
        if (
            self.reason is not None
            and self.reason is not MalformedResponseReason.CLASSIFIER_FAILED
            and self.type != response_error_type(self.reason)
        ):
            raise ValueError("invalid HTTP response classification")
        if self.cause is not None and (
            not isinstance(self.reason, ServiceReportedFailureReason)
            or type(self.cause) is not str
            or CAUSE_TOKEN.fullmatch(self.cause) is None
        ):
            raise ValueError("invalid HTTP service cause")
        if self.url_refusal is not None and self.url_refusal not in _URL_REFUSAL_KINDS:
            raise ValueError("invalid HTTP URL refusal")
        require_int(self.refused_body_size, "refused_body_size", optional=True, min_value=0)
        require_int(self.body_limit, "body_limit", optional=True, min_value=1)
        if self.refused_body_size is None:
            if self.body_limit is not None:
                raise ValueError("invalid HTTP body limit")
        elif (
            self.status_code is None
            or self.reason not in HTTP_BODY_POLICY_CODES
            or (self.body_limit is None) is (self.reason is ResponseRefusedReason.SIZE_LIMIT)
            or (self.body_limit is not None and self.refused_body_size <= self.body_limit)
        ):
            raise ValueError("invalid HTTP body refusal")
        if self.type == "InterruptedError" and self.request_sent is False:
            if (
                self.message not in self.interruption_messages
                or self.service is not None
                or self.refusal_category is not None
                or self.wait_budget_seconds is not None
                or self.status_code is not None
                or self.reason is not None
            ):
                raise ValueError("Invalid HTTP limiter interruption evidence")
            return
        if self.type == InvalidHTTPHeaderValue.code:
            if (
                self.message != InvalidHTTPHeaderValue.message
                or self.request_sent is not False
                or self.status_code is not None
                or self.service is not None
                or self.reason is not None
                or self.refusal_category is not None
                or self.wait_budget_seconds is not None
            ):
                raise ValueError("Invalid HTTP header refusal evidence")
            return
        if (
            self.type == LimiterWaitExceeded.__name__
            or (self.type == "HTTPPolicyError" and self.message == "limiter_wait_exceeded")
            or self.refusal_category is not None
            or self.wait_budget_seconds is not None
            or self.service is not None
            or (self.request_sent is not None and self.request_sent is not True)
        ):
            self.to_limiter_refusal()

    @classmethod
    def invalid_header(cls) -> HTTPCallError:
        return cls(type=InvalidHTTPHeaderValue.code, message=InvalidHTTPHeaderValue.message, request_sent=False)

    @classmethod
    def interrupted_before_send(cls, message: str = LimiterWaitInterrupted.message) -> HTTPCallError:
        return cls(type="InterruptedError", message=message, request_sent=False)

    @classmethod
    def from_limiter_refusal(cls, exc: LimiterWaitExceeded) -> HTTPCallError:
        return cls(
            type=type(exc).__name__,
            message=str(exc),
            service=exc.service,
            refusal_category=exc.refusal_category,
            wait_budget_seconds=exc.wait_budget_seconds,
            request_sent=exc.request_sent,
        )

    def to_limiter_refusal(self) -> LimiterWaitExceeded:
        return _checked_limiter_refusal(self)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to audit-trail dict.

        Includes ``status_code`` only when not None.
        """
        d: dict[str, Any] = {
            "type": self.type,
            "message": self.message,
        }
        if self.status_code is not None:
            d["status_code"] = self.status_code
        if self.reason is not None:
            d["reason"] = self.reason.value
        if self.cause is not None:
            d["cause"] = self.cause
        if self.url_refusal is not None:
            d["url_refusal"] = self.url_refusal
        if self.refused_body_size is not None:
            d["refused_body_size"] = self.refused_body_size
        if self.body_limit is not None:
            d["body_limit"] = self.body_limit
        if self.refusal_category is not None:
            d["service"] = self.service
            d["refusal_category"] = self.refusal_category
            d["wait_budget_seconds"] = self.wait_budget_seconds
        if self.request_sent is not None:
            d["request_sent"] = self.request_sent
        return d
