"""Audited HTTP client with automatic call recording.

Provides SSRF-safe HTTP methods via get_ssrf_safe() which uses IP pinning
to prevent DNS rebinding attacks. See core/security/web.py for details.
"""

from __future__ import annotations

import base64
import binascii
import json as json_module
import math
import re
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from ipaddress import IPv4Network, IPv6Network
from threading import Lock
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Never, final

import httpx
import structlog

import elspeth.contracts.errors as contract_errors
from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.audit import validate_call_admission_outcome
from elspeth.contracts.audited_url import audited_url
from elspeth.contracts.audited_url import fingerprint_url as _fingerprint_url
from elspeth.contracts.call_data import (
    CallPayload,
    HTTPCallError,
    HTTPCallRequest,
    HTTPCallResponse,
    HTTPDecodedBodyEvidence,
    HTTPRedirectReplayHop,
    HTTPResponseTransport,
    MultipartMetadata,
    RawCallPayload,
    encode_urlencoded_form,
    validate_multipart_form,
)
from elspeth.contracts.call_dispatch import InvalidCallRequest, PendingCall
from elspeth.contracts.coordination import CoordinationToken, WorkerMembershipToken
from elspeth.contracts.enums import CallEffect, RunMode
from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, LimiterWaitInterrupted, TransformErrorReason
from elspeth.contracts.events import ExternalCallCompleted
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue, reject_http_header, require_http_headers
from elspeth.contracts.http_policy import HTTP_FAILURE_CODES, HTTPAuditPolicy, HTTPFailureCode
from elspeth.contracts.json_parser import _reject_duplicate_keys, _reject_non_finite, check_json_depth, parse_json_bounded
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES, KnownSentValues
from elspeth.contracts.malformed_response import (
    HTTP_BODY_POLICY_CODES,
    HTTPBodyReason,
    MalformedResponseError,
    MalformedResponseReason,
    ResponseReason,
    ResponseRefusedError,
    ResponseRefusedReason,
    ServiceReportedFailureError,
    ServiceReportedFailureReason,
    response_error_type,
)
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.core.security.web import (
    HTTPOrigin,
    NetworkError,
    SSRFBlockedError,
    SSRFSafeRequest,
    contains_ascii_control_character,
    recorded_url_refusal,
    validate_allowed_http_origin,
    validate_url_for_ssrf,
)
from elspeth.plugins.infrastructure.clients.base import AuditedClientBase, CallTiming, TelemetryEmitCallback
from elspeth.plugins.infrastructure.clients.deadline import (
    DeadlineHTTPTransport,
    HTTPDeadline,
    HTTPDeadlineExceeded,
    InvalidRedirectURL,
    deadline_bound_client,
    http_deadline_scope,
)
from elspeth.plugins.infrastructure.clients.fingerprinting import (
    AuditedHeaders,
    audited_response_headers,
    names_second_address,
    row_url_fingerprint_refusal,
    safe_http_error_text,
)
from elspeth.plugins.infrastructure.clients.fingerprinting import (
    fingerprint_headers as _fingerprint_headers,
)
from elspeth.plugins.infrastructure.clients.fingerprinting import (
    fingerprint_params as _fingerprint_params,
)
from elspeth.plugins.infrastructure.clients.fingerprinting import (
    is_sensitive_header as _is_sensitive_header_fn,
)
from elspeth.plugins.infrastructure.clients.response_text import (
    MediaType,
    ResponseAdmissionError,
    decode_representation,
    has_no_content,
    response_media_type,
)

logger = structlog.get_logger(__name__)

LOGICAL_URL_EXTENSION = "elspeth_logical_url"

_FINGERPRINTED_AUTH = re.compile(r"<fingerprint:[0-9a-f]{64}>\Z")


def _admit_raw_redirect_location(response: httpx.Response, *, manual_follow: bool, logical_url: str) -> None:
    """Admit the raw URI reference before httpx builds a redirect request.

    ``logical_url`` is the requested address with its host name. A redirect
    that we follow is resolved against it.
    """
    if response.has_redirect_location or (manual_follow and response.is_redirect and "location" in response.headers):
        if manual_follow and len(response.headers.get_list("location")) > 1:
            raise SSRFBlockedError("Redirect names more than one target", kind="malformed_url")
        location = response.headers["location"]
        if not location.isascii():
            raise SSRFBlockedError("Redirect Location is not ASCII", kind="malformed_url")
        if contains_ascii_control_character(location):
            raise SSRFBlockedError("Redirect Location contains an ASCII control character", kind="malformed_url")
        if manual_follow and names_second_address(location):
            raise SSRFBlockedError("Redirect names more than one target", kind="malformed_url")
        if manual_follow:
            try:
                # Reading the host decodes an IDNA name.
                _ = httpx.URL(logical_url).join(location).host
            except (httpx.InvalidURL, UnicodeError):
                raise _invalid_redirect_url() from None


def _invalid_redirect_url() -> SSRFBlockedError:
    return SSRFBlockedError("Redirect Location is not a valid URL", kind="malformed_url")


@contextmanager
def _refuse_invalid_redirect() -> Iterator[None]:
    """Refuse a ``Location`` that HTTPX cannot use, like each other refused redirect target."""
    try:
        yield
    except InvalidRedirectURL:
        raise _invalid_redirect_url() from None


def _received_headers(response: httpx.Response) -> httpx.Headers:
    if "elspeth_received_headers" not in response.extensions:
        return response.headers
    headers = response.extensions["elspeth_received_headers"]
    if not isinstance(headers, httpx.Headers):
        raise contract_errors.FrameworkBugError("invalid received HTTP headers")
    return headers


# Transport failures a live call records as ERROR with no response payload
# (``HTTPCallError(type=type(e).__name__, message=...)``) and that replay can
# rebuild as the same exception class from the recorded name and message
# alone. A refused redirect target is rebuilt from its recorded
# ``url_refusal``, and a refused body from its recorded reason and sizes.
# Anything else cannot be reconstructed faithfully and is refused.
_REPLAYABLE_TRANSPORT_ERRORS: Mapping[str, type[httpx.TransportError]] = MappingProxyType(
    {
        cls.__name__: cls
        for cls in (
            httpx.ConnectTimeout,
            httpx.ReadTimeout,
            httpx.WriteTimeout,
            httpx.PoolTimeout,
            httpx.ConnectError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.CloseError,
            httpx.ProxyError,
            httpx.UnsupportedProtocol,
            httpx.LocalProtocolError,
            httpx.RemoteProtocolError,
            InvalidRedirectURL,
        )
    }
)


def _redirect_refusal_error(status_code: int) -> HTTPCallError:
    """A sent parent keeps its own status. Only the refused hop is unsent."""
    return HTTPCallError(type="HTTPRedirectError", message="Redirect permit wait exceeded", status_code=status_code, request_sent=True)


def _replayed_redirect_target(response: httpx.Response, logical_url: str) -> str:
    """Resolve retained Location against the hostname URL, as for a live hop."""
    if not response.is_redirect or "location" not in response.headers or not response.headers["location"]:
        raise AuditIntegrityError("Missing retained redirect destination")
    try:
        return str(httpx.URL(logical_url).join(response.headers["location"]))
    except (httpx.InvalidURL, ValueError) as exc:
        raise AuditIntegrityError("Invalid retained redirect destination") from exc


def _is_same_address(recorded_url: str, url: str) -> bool:
    """Whether both addresses lead to the same request on the wire. HTTPX writes one of them in its own spelling."""
    try:
        recorded, given = (httpx.URL(address) for address in (recorded_url, audited_url(url).value))
        return (recorded.raw_scheme, recorded.raw_host, recorded.port, recorded.raw_path) == (
            given.raw_scheme,
            given.raw_host,
            given.port,
            given.raw_path,
        )
    except httpx.InvalidURL as exc:
        raise AuditIntegrityError("Invalid retained request address") from exc


def _retained_limiter_refusal(evidence: ReplayCallEvidence) -> LimiterWaitExceeded:
    error = evidence.error_data
    if (
        evidence.status is not CallStatus.ERROR
        or evidence.response_data is not None
        or error is None
        or evidence.latency_ms is not None
        or evidence.limiter_wait_ms is None
    ):
        raise AuditIntegrityError("Invalid HTTP limiter refusal")
    refusal = LimiterWaitExceeded.from_audit_dict(error)
    if error != refusal.to_audit_dict():
        raise AuditIntegrityError("Invalid HTTP limiter refusal")
    return refusal


type _URLRefusal = SSRFBlockedError | NetworkError
type _ReplayFailure = tuple[
    httpx.TransportError | LimiterWaitExceeded | InvalidHTTPHeaderValue | HTTPResponseBodyRefused | _URLRefusal, RawCallPayload
]


def _ends_redirects_in_replay(error: Exception) -> bool:
    """Whether replay can rebuild this failure of a redirect hop from the hop's record."""
    name = type(error).__name__
    return type(error) in (LimiterWaitExceeded, SSRFBlockedError, NetworkError, HTTPResponseBodyRefused) or (
        name in _REPLAYABLE_TRANSPORT_ERRORS and type(error) is _REPLAYABLE_TRANSPORT_ERRORS[name]
    )


def _recorded_redirect_limit(evidence: ReplayCallEvidence, *, request: httpx.Request) -> httpx.TooManyRedirects | None:
    """Rebuild the failure of a chain in which every permitted hop answered with another redirect."""
    error = evidence.error_data
    if evidence.status is not CallStatus.ERROR or error is None or set(error) != {"type", "message"}:
        return None
    if error["type"] != httpx.TooManyRedirects.__name__ or type(error["message"]) is not str:
        return None
    return httpx.TooManyRedirects(error["message"], request=request)


def _recorded_body_refusal(evidence: ReplayCallEvidence) -> HTTPResponseBodyRefused:
    """Rebuild the refusal of a body from the error and the bounded response which the call recorded."""
    error, response = evidence.error_data, evidence.response_data
    if evidence.status is not CallStatus.ERROR or error is None or response is None:
        raise AuditIntegrityError("Invalid HTTP body refusal")
    try:
        (reason,) = [known for known in HTTP_BODY_POLICY_CODES if known == error["reason"]]
        recorded = HTTPCallError(
            type=error["type"],
            message=error["message"],
            status_code=error["status_code"],
            reason=reason,
            refused_body_size=error["refused_body_size"],
            body_limit=error["body_limit"] if "body_limit" in error else None,
        )
        payload = HTTPCallResponse(
            status_code=response["status_code"], headers=response["headers"], body_size=response["body_size"], body=response["body"]
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AuditIntegrityError("Invalid HTTP body refusal") from exc
    refusal = HTTPResponseBodyRefused(
        reason=reason,
        response_payload=payload,
        body_size=recorded.refused_body_size if recorded.body_limit is not None else None,
        max_body_bytes=recorded.body_limit,
    )
    # A response with other fields was accepted, or begins a chain of redirects.
    if canonical_json(error) != canonical_json(_http_error_evidence(refusal).to_dict()) or canonical_json(response) != canonical_json(
        refusal.response_data
    ):
        raise AuditIntegrityError("Contradictory HTTP body refusal")
    return refusal


def _recorded_transport_failure(evidence: ReplayCallEvidence, *, request: httpx.Request) -> _ReplayFailure | None:
    """Rebuild a recorded transport failure and its error evidence, or None when the evidence is not one.

    Header and limiter refusals have their own closed pre-dispatch shapes.
    A refused redirect target names the check which refused it. A refused
    body has its sizes; if the call kept a chain of redirects, the refusal
    belongs to the last redirect.
    Library transport failures name a class in ``_REPLAYABLE_TRANSPORT_ERRORS``.
    """
    error = evidence.error_data
    if error is None:
        return None
    if "type" in error and error["type"] == LimiterWaitExceeded.__name__:
        return _retained_limiter_refusal(evidence), RawCallPayload(error)
    if "type" in error and error["type"] in (InvalidHTTPHeaderValue.code, InvalidHTTPHeaderValue.__name__):
        validate_call_admission_outcome(
            call_type=CallType.HTTP,
            status=evidence.status,
            error_data=error,
            latency_ms=evidence.latency_ms,
            limiter_wait_ms=evidence.limiter_wait_ms,
            has_response=evidence.response_data is not None,
            has_provider_usage=evidence.token_usage.has_data,
        )
        return InvalidHTTPHeaderValue(), RawCallPayload(error)
    if "refused_body_size" in error and not (evidence.response_data is not None and "transport" in evidence.response_data):
        return _recorded_body_refusal(evidence), RawCallPayload(error)
    if evidence.status is not CallStatus.ERROR or evidence.response_data is not None:
        return None
    if set(error) - {"url_refusal"} != {"type", "message"}:
        return None
    error_type = error["type"]
    message = error["message"]
    if "url_refusal" in error and type(message) is str:
        refusal = recorded_url_refusal(error["url_refusal"], message)
        return (refusal, RawCallPayload(error)) if refusal is not None and error_type == type(refusal).__name__ else None
    if type(error_type) is not str or type(message) is not str or error_type not in _REPLAYABLE_TRANSPORT_ERRORS:
        return None
    return _REPLAYABLE_TRANSPORT_ERRORS[error_type](message, request=request), RawCallPayload(error)


def _admit_replay_request(
    evidence: ReplayCallEvidence, *, request: httpx.Request, request_headers: dict[str, str], timing: CallTiming
) -> _ReplayFailure | None:
    """Check the current headers before adopting a dispatched request's outcome.

    Development-mode audit records may omit sensitive headers. A source match
    alone cannot admit their current values. A retained pre-dispatch refusal
    already determines the outcome without constructing a sendable request.
    """
    failure = _recorded_transport_failure(evidence, request=request)
    if failure is None or type(failure[0]) not in (LimiterWaitExceeded, InvalidHTTPHeaderValue):
        require_http_headers(request_headers)
    timing.latency_ms = evidence.latency_ms
    timing.limiter_wait_ms = evidence.limiter_wait_ms
    return failure


if TYPE_CHECKING:
    from elspeth.contracts import Call
    from elspeth.contracts.audit_protocols import CallRecorder
    from elspeth.contracts.call_mode import CallModeSession, ReplayCallEvidence
    from elspeth.contracts.contexts import LimiterProtocol


class HTTPRedirectFingerprintRefused(Exception):
    """A redirect target cannot be recorded with the current fingerprint settings."""

    def __init__(self, reason: TransformErrorReason) -> None:
        super().__init__(reason["error"])
        self._reason = reason

    def as_transform_reason(self) -> TransformErrorReason:
        return self._reason


class HTTPResponseBodyRefused(httpx.HTTPError):
    """A received representation failed a check before service classification."""

    def __init__(
        self,
        *,
        reason: HTTPBodyReason,
        response_payload: HTTPCallResponse,
        body_size: int | None = None,
        max_body_bytes: int | None = None,
    ) -> None:
        if type(reason) not in (MalformedResponseReason, ResponseRefusedReason) or reason not in HTTP_BODY_POLICY_CODES:
            raise ValueError("invalid HTTP body refusal classification")
        if reason is ResponseRefusedReason.SIZE_LIMIT:
            if type(body_size) is not int or type(max_body_bytes) is not int or not body_size > max_body_bytes > 0:
                raise ValueError("HTTP size refusal requires the observed size and exceeded limit")
        elif body_size is not None or max_body_bytes is not None:
            raise ValueError("unexpected HTTP size refusal evidence")
        super().__init__(reason.value)
        self.reason = reason
        self.body_size = body_size
        self.max_body_bytes = max_body_bytes
        self.response_payload = response_payload
        self.response_data = response_payload.to_dict()

    def as_transform_reason(self) -> TransformErrorReason:
        """Preserve the owner of the refusal in the downstream row result."""
        if self.reason is ResponseRefusedReason.SIZE_LIMIT:
            if self.body_size is None or self.max_body_bytes is None:
                raise contract_errors.FrameworkBugError("HTTP size refusal missing the exceeded limit or measured size")
            return {
                "reason": "body_too_large",
                "error": f"response body {self.body_size} bytes exceeds max_body_bytes {self.max_body_bytes}",
                "body_size": self.body_size,
                "max_body_bytes": self.max_body_bytes,
            }
        return {
            "reason": "malformed_response" if isinstance(self.reason, MalformedResponseReason) else "api_error",
            "error": str(self),
            "error_type": self.reason.value,
        }


_DECODE_CHUNK_BYTES = 64 * 1024
_DEFLATE_PREFIX_BYTES = 64 * 1024
_MAX_CODING_LAYERS = 16
_CODING_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+")


@dataclass(slots=True, kw_only=True)
class _ResponseBodyReader:
    """Read encoded octets once, checking each coding before delivery.

    The transport owns the lifetime of the stream. Each decompressor supplies
    bounded chunks to the next, so a stacked response never needs a complete
    intermediate buffer. Only wire bytes and final decoded bytes consume the
    corresponding configured budgets.
    """

    response: httpx.Response
    audit_headers: Callable[[httpx.Response], dict[str, str]]
    policy: HTTPAuditPolicy
    deadline: HTTPDeadline | None
    decoded_cap: int | None
    encoded_cap: int | None
    ratio: int | None
    known_sent_values: KnownSentValues
    captured: bytearray = field(default_factory=bytearray, init=False)
    encoded_size: int = field(default=0, init=False)

    def _check_deadline(self) -> None:
        if self.deadline is not None:
            self.deadline.remaining()

    def evidence(self, failure: HTTPFailureCode | None = None) -> HTTPDecodedBodyEvidence:
        return HTTPDecodedBodyEvidence(base64.b64encode(self.captured).decode("ascii"), len(self.captured), failure is None, failure)

    def _replace_known_sent_values(self) -> None:
        extensions = self.response.extensions
        self.captured = bytearray(self.known_sent_values.replaced(bytes(self.captured)))
        if "reason_phrase" in extensions:
            extensions["reason_phrase"] = self.known_sent_values.replaced(extensions["reason_phrase"])
        self.response.headers = httpx.Headers([(name, self.known_sent_values.replaced(value)) for name, value in self.response.headers.raw])

    def incomplete_payload(self, failure: HTTPFailureCode) -> HTTPCallResponse:
        self._replace_known_sent_values()
        return HTTPCallResponse(
            status_code=self.response.status_code,
            headers=self.audit_headers(self.response),
            body_size=len(self.captured),
            body={"_incomplete": True, "_error": failure},
            decoded_body=self.evidence(failure),
        )

    def _refuse(self, reason: HTTPBodyReason, *, size: int | None = None, limit: int | None = None) -> Never:
        self._replace_known_sent_values()
        if self.policy is HTTPAuditPolicy.POWER_AUTOMATE_V1:
            payload = self.incomplete_payload(HTTP_BODY_POLICY_CODES[reason])
        else:
            observed = len(self.captured) if size is None else size
            payload = HTTPCallResponse(
                status_code=self.response.status_code,
                headers=self.audit_headers(self.response),
                body_size=observed,
                body={
                    "_truncated": True,
                    "_reason": reason.value,
                    "_captured_body": False,
                    "_observed_body_size": observed,
                    "_max_body_bytes": self.decoded_cap if limit is None else limit,
                },
            )
        raise HTTPResponseBodyRefused(reason=reason, response_payload=payload, body_size=size, max_body_bytes=limit)

    def _codings(self) -> list[str]:
        headers = self.response.headers
        if "content-encoding" not in headers:
            return []
        # RFC 9110 list recipients ignore empty elements. Check token syntax
        # before deciding whether the complete list is supported.
        tokens = [item.strip(" \t") for item in headers["content-encoding"].split(",")]
        if any(token and not _CODING_TOKEN.fullmatch(token) for token in tokens):
            self._refuse(MalformedResponseReason.CONTENT_CODING_INVALID)
        codings = [token.lower() for token in tokens if token and token.lower() != "identity"]
        if len(codings) > _MAX_CODING_LAYERS or any(coding not in {"gzip", "x-gzip", "deflate"} for coding in codings):
            self._refuse(ResponseRefusedReason.CONTENT_CODING_NOT_SUPPORTED)
        return codings

    def _encoded_chunks(self) -> Iterator[bytes]:
        # Read the raw SyncByteStream directly. HTTPX's eager Response(content=)
        # also retains the encoded ByteStream, but its .content may already be
        # decoded and its iter_raw() is marked consumed. A decoded cache cannot
        # prove a complete trailer or an encoded length.
        stream = self.response.stream
        if not isinstance(stream, httpx.SyncByteStream):
            raise contract_errors.FrameworkBugError("expected a synchronous HTTP response stream")
        headers = self.response.headers
        length: str | None = None
        if "content-length" in headers:
            for item in headers["content-length"].split(","):
                digits = item.strip(" \t")
                if not digits.isascii() or not digits.isdecimal():
                    self._refuse(MalformedResponseReason.CONTENT_INVALID)
                normalized = digits.lstrip("0") or "0"
                if length is not None and normalized != length:
                    self._refuse(MalformedResponseReason.CONTENT_INVALID)
                length = normalized
        try:
            for raw in stream:
                self._check_deadline()
                self.encoded_size += len(raw)
                if self.encoded_cap is not None and self.encoded_size > self.encoded_cap:
                    self._refuse(ResponseRefusedReason.SIZE_LIMIT, size=self.encoded_size, limit=self.encoded_cap)
                for offset in range(0, len(raw), _DECODE_CHUNK_BYTES):
                    yield raw[offset : offset + _DECODE_CHUNK_BYTES]
                self._check_deadline()
        except (httpx.StreamConsumed, httpx.StreamClosed):
            self._refuse(ResponseRefusedReason.LENGTH_UNMEASURED)
        except httpx.RequestError as error:
            error.request = self.response.request
            raise
        if self.response.num_bytes_downloaded and self.response.num_bytes_downloaded != self.encoded_size:
            self._refuse(ResponseRefusedReason.LENGTH_UNMEASURED)
        if length is not None and length != str(self.encoded_size):
            self._refuse(MalformedResponseReason.CONTENT_INVALID)

    def _decode(self, chunks: Iterator[bytes], coding: str, *, final_layer: bool) -> Iterator[bytes]:
        gzip = coding in {"gzip", "x-gzip"}
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if gzip else zlib.MAX_WBITS)
        # Some services use raw DEFLATE. Retry only before the wrapped
        # decoder emits any bytes and only from a bounded encoded prefix.
        prefix = None if gzip else bytearray()
        retry_limited = False
        for pending in chunks:
            while True:
                self._check_deadline()
                if decoder.eof:
                    if not gzip:
                        self._refuse(MalformedResponseReason.CONTENT_CODING_INVALID)
                    # A gzip file is a sequence of complete members. This
                    # handles boundaries both within and between wire chunks.
                    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                bound = _DECODE_CHUNK_BYTES
                if final_layer and self.decoded_cap is not None:
                    bound = min(bound, self.decoded_cap - len(self.captured) + 1)
                # A valid wrapped stream can begin with many empty blocks.
                # Commit to that stream at the retry boundary, independently
                # of wire chunking. Only a later need to retry hits the cap.
                if prefix is not None and len(prefix) == _DEFLATE_PREFIX_BYTES:
                    prefix = None
                    retry_limited = True
                block = pending if prefix is None else pending[: _DEFLATE_PREFIX_BYTES - len(prefix)]
                try:
                    data = decoder.decompress(block, bound)
                except zlib.error:
                    if retry_limited:
                        self._refuse(ResponseRefusedReason.SIZE_LIMIT, size=_DEFLATE_PREFIX_BYTES + 1, limit=_DEFLATE_PREFIX_BYTES)
                    if prefix is None:
                        self._refuse(MalformedResponseReason.CONTENT_CODING_INVALID)
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    pending = bytes(prefix) + pending
                    prefix = None
                    continue
                remainder = decoder.unused_data if decoder.eof else decoder.unconsumed_tail
                consumed = len(block) - len(remainder)
                if block and not data and consumed == 0:
                    self._refuse(ResponseRefusedReason.DECODER_STALLED)
                if data or decoder.eof:
                    prefix = None
                    retry_limited = False
                elif prefix is not None:
                    prefix.extend(block[:consumed])
                if data:
                    yield data
                pending = remainder if len(block) == len(pending) else pending[consumed:]
                # A full output block can leave bytes buffered inside zlib
                # even after it consumes the last input octet. Drain them
                # under the same limit before asking for another wire chunk.
                if not pending and (decoder.eof or len(data) < bound):
                    break
        # zlib sets eof only after the trailer has been consumed and verified.
        # flush() alone can succeed for incomplete streams.
        if not decoder.eof:
            self._refuse(MalformedResponseReason.CONTENT_CODING_INVALID)

    def read(self) -> None:
        self._check_deadline()
        if has_no_content(self.response):
            self._replace_known_sent_values()
            return
        codings = self._codings()
        chunks = self._encoded_chunks()
        for layer, coding in enumerate(reversed(codings), start=1):
            chunks = self._decode(chunks, coding, final_layer=layer == len(codings))
        for data in chunks:
            if self.decoded_cap is not None and len(self.captured) + len(data) > self.decoded_cap:
                size = len(self.captured) + len(data)
                self.captured.extend(data[: self.decoded_cap - len(self.captured)])
                self._refuse(ResponseRefusedReason.SIZE_LIMIT, size=size, limit=self.decoded_cap)
            self.captured.extend(data)
            self._check_deadline()
        self._check_deadline()
        if codings and self.ratio is not None and len(self.captured) > self.encoded_size * self.ratio:
            self._refuse(ResponseRefusedReason.DECOMPRESSION_RATIO)
        self._replace_known_sent_values()


class HTTPResponseAuditRejectedError(httpx.HTTPError):
    """Response refused before any raw body/header enters audit or telemetry."""

    def __init__(self, response: HTTPCallResponse | None = None) -> None:
        super().__init__("HTTP response rejected by audit policy")
        self.response_payload = (
            None
            if response is None
            else HTTPCallResponse(
                status_code=response.status_code,
                headers={},
                body_size=response.body_size,
                body={"_redacted": True, "_reason": "audit_response_rejected"} if response.body_size is not None else None,
            )
        )
        self.response_data = None if self.response_payload is None else self.response_payload.to_dict()


class HTTPPolicyError(httpx.HTTPError):
    """A value-free external failure with separately retained body evidence."""

    def __init__(
        self,
        code: HTTPFailureCode,
        *,
        response_payload: HTTPCallResponse | None = None,
        limiter_refusal: LimiterWaitExceeded | None = None,
        reason: HTTPBodyReason | None = None,
    ) -> None:
        if code not in HTTP_FAILURE_CODES:
            raise ValueError("HTTP policy error requires a closed failure code")
        if code == "limiter_wait_exceeded":
            if type(limiter_refusal) is not LimiterWaitExceeded or response_payload is not None:
                raise ValueError("HTTP policy requires a no-send limiter refusal")
        elif limiter_refusal is not None:
            raise ValueError("unexpected HTTP limiter refusal")
        if reason is not None:
            if (
                type(reason) not in (MalformedResponseReason, ResponseRefusedReason)
                or reason not in HTTP_BODY_POLICY_CODES
                or HTTP_BODY_POLICY_CODES[reason] != code
            ):
                raise ValueError("invalid HTTP policy body classification")
        elif code in HTTP_BODY_POLICY_CODES.values():
            raise ValueError("HTTP policy body failure requires a classified reason")
        super().__init__(code)
        self.code = code
        self.reason = reason
        self.response_payload = response_payload
        self.limiter_refusal = limiter_refusal


def _http_error_evidence(error: Exception, *, policy_code: HTTPFailureCode | None = None) -> HTTPCallError:
    if isinstance(error, contract_errors.PermitWaitLoss):
        return HTTPCallError.interrupted_before_send(type(error).__name__)
    if isinstance(error, LimiterWaitInterrupted):
        return HTTPCallError.interrupted_before_send()
    if isinstance(error, LimiterWaitExceeded):
        return HTTPCallError.from_limiter_refusal(error)
    if isinstance(error, HTTPPolicyError) and error.limiter_refusal is not None:
        return HTTPCallError.from_limiter_refusal(error.limiter_refusal)
    if isinstance(error, (HTTPResponseBodyRefused, HTTPPolicyError)) and error.reason is not None:
        refused = error if policy_code is None and isinstance(error, HTTPResponseBodyRefused) else None
        return HTTPCallError(
            type=response_error_type(error.reason),
            message=error.reason.value if policy_code is None else policy_code,
            status_code=error.response_payload.status_code if error.response_payload is not None else None,
            reason=error.reason,
            refused_body_size=refused.response_payload.body_size if refused is not None else None,
            body_limit=refused.max_body_bytes if refused is not None else None,
        )
    message = policy_code if policy_code is not None else safe_http_error_text(str(error))
    return HTTPCallError(
        type="HTTPPolicyError" if policy_code is not None else type(error).__name__,
        message=message if message.strip() else type(error).__name__,
        url_refusal=error.kind if policy_code is None and (type(error) is SSRFBlockedError or type(error) is NetworkError) else None,
    )


def _policy_failure_code(error: Exception) -> HTTPFailureCode:
    if isinstance(error, HTTPPolicyError):
        return error.code
    if isinstance(error, LimiterWaitExceeded):
        return "limiter_wait_exceeded"
    if isinstance(error, (HTTPDeadlineExceeded, httpx.TimeoutException)):
        return "deadline_exceeded"
    if isinstance(error, HTTPResponseBodyRefused):
        return HTTP_BODY_POLICY_CODES[error.reason]
    if isinstance(error, contract_errors.TIER_1_ERRORS):
        return "authority_refused"
    return "transport_failed"


# Nesting bound for GENERIC-policy JSON response bodies; matches the
# POWER_AUTOMATE_V1 bound below and keeps the recorder's recursive
# canonicalization far from the interpreter's recursion limit.
GENERIC_JSON_MAX_DEPTH = 64


def _policy_json_body(response: httpx.Response, media_type: MediaType) -> Any:
    """Apply the strict JSON hooks with fixed diagnostics and bounded depth."""
    try:
        text, _ = decode_representation(response.content, media_type, media="json")
    except (MalformedResponseError, ResponseRefusedError):
        return {"_json_parse_failed": True, "_error": "invalid_encoding"}
    try:
        check_json_depth(text, max_depth=64)
    except ValueError:
        return {"_json_parse_failed": True, "_error": "depth_exceeded"}

    def finite_float(value: str) -> float:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("invalid_json")
        return parsed

    try:
        return json_module.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
            parse_float=finite_float,
        )
    except (ValueError, RecursionError):
        return {"_json_parse_failed": True, "_error": "invalid_json"}


@final
@dataclass(frozen=True, slots=True, kw_only=True)
class TransportOnly:
    """A reviewed request whose call status depends only on HTTP status."""

    rows: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            type(self.rows) is not tuple
            or not self.rows
            or any(type(row) is not str or re.fullmatch(r"Z-[0-9]+", row) is None for row in self.rows)
        ):
            raise ValueError("TransportOnly requires one or more intake row identifiers")


type ResponseRejection = MalformedResponseError | ResponseRefusedError | ServiceReportedFailureError | ResponseAdmissionError
type ResponseClassifier = Callable[[httpx.Response], ResponseReason | ServiceReportedFailureError | None] | TransportOnly


def _begin_request_timing(timing: CallTiming | None) -> CallTiming:
    """Clear both measurements before validation or admission can fail."""
    if timing is None:
        return CallTiming()
    timing.latency_ms = None
    timing.limiter_wait_ms = None
    return timing


def _require_response_classifier(classifier: ResponseClassifier) -> None:
    if type(classifier) is not TransportOnly and not callable(classifier):
        raise TypeError("response_classifier must be callable or TransportOnly")


class ResponseParse[T]:
    """Share one admitted value or owned response rejection for each response object."""

    def __init__(self, parse: Callable[[httpx.Response], T]) -> None:
        self._parse = parse
        self._parsed: tuple[httpx.Response, T] | None = None
        self._rejected: tuple[httpx.Response, ResponseRejection] | None = None

    def __call__(self, response: httpx.Response) -> T:
        if self._parsed is not None and self._parsed[0] is response:
            return self._parsed[1]
        if self._rejected is not None and self._rejected[0] is response:
            raise self._rejected[1]
        try:
            value = self._parse(response)
        except (MalformedResponseError, ResponseRefusedError, ServiceReportedFailureError, ResponseAdmissionError) as exc:
            self._rejected = (response, exc)
            raise
        self._parsed = (response, value)
        return value

    def classify(self, response: httpx.Response) -> ResponseReason | ServiceReportedFailureError | None:
        try:
            self(response)
        except (MalformedResponseError, ResponseRefusedError) as exc:
            return exc.reason
        except ServiceReportedFailureError as exc:
            return exc
        return None


def _classify_response(
    response: httpx.Response, classifier: Callable[[httpx.Response], ResponseReason | ServiceReportedFailureError | None]
) -> ResponseReason | ServiceReportedFailureError | None:
    try:
        return classifier(response)
    except (MalformedResponseError, ResponseRefusedError) as rejection:
        return rejection.reason
    except ServiceReportedFailureError as failure:
        return failure


def _http_status_error(status_code: int, policy: HTTPAuditPolicy) -> HTTPCallError:
    message = "transport_failed" if policy is HTTPAuditPolicy.POWER_AUTOMATE_V1 else f"HTTP {status_code}"
    return HTTPCallError(type="HTTPError", message=message, status_code=status_code)


def _redirect_hop_verdict(status_code: int, policy: HTTPAuditPolicy) -> tuple[CallStatus, HTTPCallError | None]:
    """A hop records transport status. Service classification belongs to the parent."""
    if status_code < 400:
        return CallStatus.SUCCESS, None
    return CallStatus.ERROR, _http_status_error(status_code, policy)


def _response_verdict(
    response: httpx.Response, classifier: ResponseClassifier, *, policy: HTTPAuditPolicy
) -> tuple[CallStatus, HTTPCallError | None, Exception | None]:
    status_code = response.status_code
    if not 200 <= status_code < 300:
        return CallStatus.ERROR, _http_status_error(status_code, policy), None
    if isinstance(classifier, TransportOnly):
        return CallStatus.SUCCESS, None, None
    try:
        if has_no_content(response):
            raise ResponseAdmissionError()
        verdict = _classify_response(response, classifier)
        if verdict is None:
            return CallStatus.SUCCESS, None, None
        reason: ResponseReason
        if isinstance(verdict, ServiceReportedFailureError):
            reason, cause = verdict.reason, verdict.cause
        else:
            reason, cause = verdict, None
        if (
            not isinstance(reason, (MalformedResponseReason, ResponseRefusedReason, ServiceReportedFailureReason))
            or reason is MalformedResponseReason.CLASSIFIER_FAILED
        ):
            raise TypeError("invalid response classifier verdict")
        error = HTTPCallError(type=response_error_type(reason), message=reason.value, status_code=status_code, reason=reason, cause=cause)
    except ResponseAdmissionError as exc:
        return CallStatus.ERROR, replace(_http_error_evidence(exc), status_code=status_code), None
    except Exception as exc:
        reason = MalformedResponseReason.CLASSIFIER_FAILED
        return CallStatus.ERROR, HTTPCallError(type=type(exc).__name__, message=reason.value, status_code=status_code, reason=reason), exc
    return CallStatus.ERROR, error, None


@dataclass(slots=True)
class _HTTPDispatch:
    """Each request owns its settlement handle, including each redirect."""

    pending: PendingCall | None = None
    publishing: bool = False

    def begin(
        self,
        client: AuditedHTTPClient,
        index: int,
        request: HTTPCallRequest,
        headers: dict[str, str],
        *,
        begin_completion: Callable[[], None] | None = None,
    ) -> None:
        require_http_headers(headers)
        # An audit exception must escape the transport's error recorder.
        self.publishing = True
        self.pending = client._begin_call(
            call_index=index,
            call_type=CallType.HTTP_REDIRECT if request.hop_number is not None else CallType.HTTP,
            effect_class=client._request_effect(request),
            request_data=request,
        )
        if begin_completion is not None:
            try:
                begin_completion()
            except InvalidCallRequest:
                self.pending.settle(status=CallStatus.ERROR, error=RawCallPayload({"type": "InvalidCallRequest", "request_sent": False}))
                raise
        self.publishing = False


class AuditedHTTPClient(AuditedClientBase):
    """HTTP client that automatically records all calls to audit trail.

    Wraps httpx to ensure every HTTP call is recorded to the Landscape
    audit trail. Supports:
    - Automatic request/response recording
    - Auth header fingerprinting (HMAC fingerprint stored, not raw secrets)
    - Latency measurement
    - Error recording
    - Telemetry emission after successful audit recording
    - Rate limiting (when limiter provided)

    Example:
        client = AuditedHTTPClient(
            execution=execution,
            state_id=state_id,
            run_id=run_id,
            telemetry_emit=telemetry_emit,
            base_url="https://api.example.com",
            post_effect=CallEffect.CHANGES,
            headers={"Authorization": "Bearer ..."},
            known_sent_values=KnownSentValues((token,)),
            limiter=registry.get_limiter("api.example.com"),
        )

        response = client.post("/v1/process", json={"data": "value"}, response_classifier=parse_process_response.classify)
        print(parse_process_response(response))
    """

    def __init__(
        self,
        execution: CallRecorder,
        state_id: str | None,
        run_id: str,
        telemetry_emit: TelemetryEmitCallback,
        *,
        timeout: float = 30.0,
        base_url: str | None = None,
        headers: dict[str, str] | None = None,
        known_sent_values: KnownSentValues,
        limiter: LimiterProtocol | None = None,
        token_id: str | None = None,
        operation_id: str | None = None,
        coordination_token: CoordinationToken | None = None,
        member_token: WorkerMembershipToken | None = None,
        work_item: TokenWorkItem | None = None,
        max_response_body_bytes: int | None = None,
        max_encoded_response_bytes: int | None = None,
        max_decompression_ratio: int | None = None,
        call_mode_session: CallModeSession | None = None,
        archived_auth_for_replay: bool = False,
        semantic_managed_identity_verify: bool = False,
        audit_policy: HTTPAuditPolicy = HTTPAuditPolicy.GENERIC,
        post_effect: CallEffect,
    ) -> None:
        """Initialize audited HTTP client.

        Args:
            execution: CallRecorder for audit trail storage
            state_id: Node state ID to associate calls with
            run_id: Pipeline run ID for telemetry correlation
            telemetry_emit: Callback to emit telemetry events
            timeout: Total wall-clock seconds from dispatch for one request
                (default: 30.0), including DNS, connect, TLS, send, headers,
                body, and every redirect hop. The service's optional limiter
                cap controls admission separately.
            base_url: Optional base URL to prepend to all requests
            headers: Default headers for all requests
            limiter: Optional rate limiter for throttling requests
            token_id: Optional token identity for telemetry correlation
            operation_id: Optional operation parent for source/sink/preflight calls
            max_response_body_bytes: Optional streaming cap for response bodies.
                When set, download aborts as soon as the observed body exceeds
                this many bytes and audit records a bounded truncation marker.
        """
        if max_response_body_bytes is not None and max_response_body_bytes <= 0:
            raise ValueError("max_response_body_bytes must be > 0 when configured")
        if not isinstance(audit_policy, HTTPAuditPolicy):
            raise TypeError("audit_policy must be HTTPAuditPolicy")
        if audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1 and max_response_body_bytes is None:
            raise ValueError("Power Automate HTTP policy requires a response body cap")
        if max_encoded_response_bytes is not None and max_encoded_response_bytes <= 0:
            raise ValueError("max_encoded_response_bytes must be > 0 when configured")
        if max_decompression_ratio is not None and max_decompression_ratio <= 0:
            raise ValueError("max_decompression_ratio must be > 0 when configured")
        if archived_auth_for_replay and (call_mode_session is None or call_mode_session.mode is not RunMode.REPLAY):
            raise ValueError("archived_auth_for_replay requires a replay call-mode session")
        if semantic_managed_identity_verify and (call_mode_session is None or call_mode_session.mode is not RunMode.VERIFY):
            raise ValueError("semantic_managed_identity_verify requires a verify call-mode session")
        super().__init__(
            execution,
            state_id,
            run_id,
            telemetry_emit,
            operation_id=operation_id,
            limiter=limiter,
            token_id=token_id,
            coordination_token=coordination_token,
            member_token=member_token,
            work_item=work_item,
        )
        self._timeout = timeout
        self._audit_policy = audit_policy
        if not isinstance(post_effect, CallEffect):
            raise TypeError("post_effect must be a CallEffect")
        self._post_effect = post_effect
        self._base_url = base_url
        self._default_headers = headers or {}
        self._known_sent_values = known_sent_values
        self._max_response_body_bytes = max_response_body_bytes
        self._max_encoded_response_bytes = max_encoded_response_bytes
        self._max_decompression_ratio = max_decompression_ratio
        self._call_mode_session = call_mode_session
        self._archived_auth_for_replay = archived_auth_for_replay
        self._semantic_managed_identity_verify = semantic_managed_identity_verify
        # Shared httpx.Client for connection pooling and TCP reuse.
        # httpx.Client is thread-safe; the internal pool handles concurrency.
        # Per-request timeouts override the default via timeout= kwarg; every
        # request runs inside http_deadline_scope so the timeout is a total.
        # follow_redirects=False: SSRF-safe methods manage redirects manually.
        # VERIFY waits until the first request has passed source-call admission.
        self._client_init_lock = Lock()
        self._client = (
            None
            if audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1
            or (call_mode_session is not None and call_mode_session.mode in (RunMode.REPLAY, RunMode.VERIFY))
            else deadline_bound_client(timeout=self._timeout)
        )

    # Delegate to shared module functions. Instance methods preserved for
    # call-site compatibility within this class.
    def _is_sensitive_header(self, header_name: str) -> bool:
        return _is_sensitive_header_fn(header_name)

    def _filter_request_headers(self, headers: dict[str, str], *, force_fingerprint_names: frozenset[str] = frozenset()) -> dict[str, str]:
        return _fingerprint_headers(
            headers,
            force_fingerprint_names=force_fingerprint_names,
            honor_development_mode=self._audit_policy is HTTPAuditPolicy.GENERIC,
        )

    def _audit_headers(self, response: httpx.Response) -> dict[str, str]:
        return self._filter_response_headers(_received_headers(response), response=response).joined()

    def _filter_response_headers(self, headers: httpx.Headers, *, response: httpx.Response | None = None) -> AuditedHeaders:
        fields = headers.multi_items()
        # h11 admits only ASCII token names, including for headers we exclude.
        if any(not name.isascii() for name, _value in fields):
            raise contract_errors.FrameworkBugError("HTTP transport returned a non-ASCII response header name")
        return audited_response_headers(fields, response=response, honor_development_mode=self._audit_policy is HTTPAuditPolicy.GENERIC)

    def _request_effect(self, request: CallPayload) -> CallEffect:
        # Only these methods are reads by themselves; every other one is what its client declares.
        if isinstance(request, HTTPCallRequest) and request.method in {"GET", "HEAD"}:
            return CallEffect.READS
        if self._audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1:
            envelope = request.json if isinstance(request, HTTPCallRequest) else None
            if envelope is not None and "operation" in envelope and envelope["operation"] in {"read", "status"}:
                return CallEffect.READS
            return CallEffect.CHANGES
        return self._post_effect

    def _record_call(
        self,
        *,
        call_index: int,
        call_type: CallType,
        status: CallStatus,
        request_data: CallPayload,
        response_data: CallPayload | None = None,
        error: CallPayload | None = None,
        latency_ms: float | None = None,
        limiter_wait_ms: float | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        llm_call_attempt: str | None = None,
        source_call_id: str | None = None,
        pending: PendingCall | None = None,
        effect_class: CallEffect | None = None,
    ) -> Call:
        """Sanitize HTTP error URLs at the shared audit persistence boundary."""
        if type(error) is HTTPCallError:
            error = replace(error, message=safe_http_error_text(error.message))
        return super()._record_call(
            pending=pending,
            effect_class=effect_class if effect_class is not None else self._request_effect(request_data),
            call_index=call_index,
            call_type=call_type,
            status=status,
            request_data=request_data,
            response_data=response_data,
            error=error,
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            approved_prompt_artifact_hash=approved_prompt_artifact_hash,
            token_usage=token_usage,
            llm_call_attempt=llm_call_attempt,
            source_call_id=source_call_id,
        )

    def _extract_provider(self, url: str) -> str:
        """Extract provider (host) from URL for telemetry.

        SECURITY: This method MUST NOT leak credentials. URLs may contain
        embedded userinfo (e.g., https://user:pass@host/). We use hostname
        only, which strips the userinfo component per RFC 3986.

        Args:
            url: Full URL

        Returns:
            Host portion of URL (e.g., "api.example.com"), without credentials
        """
        from urllib.parse import urlparse

        parsed = urlparse(url)
        # SECURITY: Use hostname (not netloc) to avoid leaking credentials.
        # netloc = [userinfo@]host[:port], hostname = just the host
        return parsed.hostname or "unknown"

    def close(self) -> None:
        """Close the underlying httpx client and release connections."""
        if self._client is not None:
            self._client.close()

    def _resolve_url(self, url: str) -> str:
        """Join base_url with path, handling slash combinations."""
        if self._base_url:
            base = self._base_url.rstrip("/")
            path = url.lstrip("/")
            return f"{base}/{path}"
        return url

    def _parse_response_body(self, response: httpx.Response, full_url: str) -> Any:
        """Parse response body at Tier 3 boundary with strict JSON validation.

        Handles JSON (with NaN/Infinity rejection), text, and binary content.
        """
        if has_no_content(response):
            return {"_binary": ""}
        # Audit can retain bytes even when no media type is available. Service
        # admission separately decides whether those bytes can be delivered.
        try:
            media_type = response_media_type(response)
        except MalformedResponseError:
            return {"_binary": base64.b64encode(response.content).decode("ascii")}
        if media_type is None:
            return {"_binary": base64.b64encode(response.content).decode("ascii")}

        content_type = media_type.essence
        if self._audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1:
            if content_type == "application/json":
                return _policy_json_body(response, media_type)
        elif media_type.is_json:
            try:
                text, _ = decode_representation(response.content, media_type, media="json")
            except (MalformedResponseError, ResponseRefusedError) as exc:
                return {"_json_parse_failed": True, "_error": exc.reason.value}
            # Bound depth and refuse overflow floats before decoding, then
            # require the canonical wire domain (e.g. integers within
            # ±(2**53-1)): the recorder hashes this body before any Call row
            # is written, so an inadmissible body must become the sentinel
            # here or the sent request would leave no audit record.
            parsed, error = parse_json_bounded(text, max_depth=GENERIC_JSON_MAX_DEPTH)
            if error is None:
                try:
                    canonical_json(parsed)
                except (ValueError, UnicodeError) as canonical_error:
                    error = str(canonical_error)
            if error is not None:
                # JSON parse failure is captured in the audit trail via the
                # _json_parse_failed sentinel dict recorded by record_call().
                return {
                    "_json_parse_failed": True,
                    "_error": error,
                    "_raw_text": text[:10_000],
                }
            return parsed

        # Text content types: text/*, application/xml, application/x-www-form-urlencoded
        is_text_content = content_type.startswith("text/") or "xml" in content_type or "form-urlencoded" in content_type
        if is_text_content:
            try:
                return decode_representation(response.content, media_type, media="text")[0]
            except (MalformedResponseError, ResponseRefusedError):
                return {"_binary": base64.b64encode(response.content).decode("ascii")}

        # Binary content as base64 for JSON serialization
        return {"_binary": base64.b64encode(response.content).decode("ascii")}

    @staticmethod
    def _ssrf_error_evidence(
        error: Exception, response: httpx.Response | None, code: HTTPFailureCode | None
    ) -> tuple[HTTPFailureCode | None, HTTPCallError]:
        if isinstance(error, InvalidHTTPHeaderValue) and response is None:
            return None, HTTPCallError.invalid_header()
        return (None if isinstance(error, contract_errors.PermitWaitLoss) else code), _http_error_evidence(error, policy_code=code)

    def _record_header_refusal(
        self,
        call_index: int,
        request: HTTPCallRequest,
        timing: CallTiming,
        *,
        redirect: bool = False,
        pending: PendingCall | None = None,
        token_id: str | None = None,
    ) -> None:
        error = HTTPCallError.invalid_header()
        if redirect:
            call = self._record_call(
                pending=pending,
                call_index=call_index,
                call_type=CallType.HTTP_REDIRECT,
                status=CallStatus.ERROR,
                request_data=request,
                error=error,
                latency_ms=timing.latency_ms,
                limiter_wait_ms=timing.limiter_wait_ms,
            )
            self._verify_redirect_call(call=call, call_index=call_index, request_data=request, status=CallStatus.ERROR, error_data=error)
            return

        self._record_and_emit(
            pending=pending,
            call_index=call_index,
            full_url=request.url,
            request_data=request.to_dict(),
            response_data=None,
            error_data=error,
            latency_ms=timing.latency_ms,
            limiter_wait_ms=timing.limiter_wait_ms,
            call_status=CallStatus.ERROR,
            request_payload=request,
            token_id_override=token_id,
        )

    def _record_and_emit(
        self,
        *,
        call_index: int,
        full_url: str,
        request_data: Mapping[str, Any],
        response_data: Mapping[str, Any] | None,
        error_data: CallPayload | None,
        latency_ms: float | None,
        limiter_wait_ms: float | None = None,
        call_status: CallStatus,
        request_payload: CallPayload,
        response_payload: CallPayload | None = None,
        token_id_override: str | None = None,
        source_call_id: str | None = None,
        classifier_failure: Exception | None = None,
        telemetry_provider: str | None = None,
        call_type_label: str = "http",
        pending: PendingCall | None = None,
    ) -> Call:
        """Record call to audit trail and emit telemetry event.

        Args:
            request_payload: Typed DTO for telemetry (e.g., HTTPCallRequest).
            response_payload: Typed DTO for telemetry (e.g., HTTPCallResponse).
            token_id_override: Per-call token_id for telemetry. When provided,
                overrides the client-level token_id. Used by batch transforms
                where a single client serves multiple tokens.

        Returns:
            Call object from Landscape recording (contains request_ref and response_ref blob hashes).
        """
        if type(error_data) is HTTPCallError:
            error_data = replace(error_data, message=safe_http_error_text(error_data.message))
        call = self._record_call(
            pending=pending,
            call_index=call_index,
            call_type=CallType.HTTP,
            status=call_status,
            request_data=request_payload,
            response_data=response_payload,
            error=error_data,
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            source_call_id=source_call_id,
        )

        secondary: Exception | None = None
        try:
            self._emit_telemetry_after_audit(
                provider=self._extract_provider(full_url) if telemetry_provider is None else telemetry_provider,
                call_status=call_status,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_data=request_data,
                response_data=response_data,
                request_payload=request_payload,
                response_payload=response_payload,
                token_id_override=token_id_override,
                call_type_label=call_type_label,
            )
            if self._call_mode_session is not None and self._call_mode_session.mode is RunMode.VERIFY:
                self._call_mode_session.verify_call(
                    call_type=CallType.HTTP,
                    request_data=request_data,
                    current_state_id=self._state_id,
                    current_operation_id=self._operation_id,
                    current_call_index=call_index,
                    current_call_id=call.call_id,
                    live_status=call_status,
                    live_response_data=response_data,
                    live_error_data=error_data.to_dict() if error_data is not None else None,
                )
        except Exception as exc:
            if classifier_failure is None:
                raise
            secondary = exc

        if classifier_failure is not None:
            if secondary is not None:
                # Keep a cause the classifier set itself; otherwise chain the secondary failure beneath it.
                if classifier_failure.__cause__ is None:
                    classifier_failure.__cause__ = secondary
                else:
                    classifier_failure.add_note(f"secondary failure after the audit write: {type(secondary).__name__}")
            if source_call_id is not None:
                raise AuditIntegrityError(
                    f"HTTP replay call {source_call_id} classifier_failed: {type(classifier_failure).__name__}"
                ) from classifier_failure
            raise classifier_failure
        return call

    def _restore_replay_response(
        self,
        evidence: ReplayCallEvidence,
        *,
        method: str,
        expected_url: str | None,
        request_headers: dict[str, str],
        redirect_hop: bool = False,
    ) -> httpx.Response:
        """Parse retained transport as untrusted audit data before any egress."""
        payload = evidence.response_data
        if payload is None:
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has no response payload")
        if "status_code" not in payload:
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has invalid status")
        if "transport" not in payload:
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} lacks exact transport")
        status_code = payload["status_code"]
        transport = payload["transport"]
        body_size = payload["body_size"] if "body_size" in payload else None
        if type(status_code) is not int or not 100 <= status_code <= 999:
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has invalid status")
        if (body_size is not None and (type(body_size) is not int or body_size < 0)) or type(transport) not in (dict, MappingProxyType):
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} lacks exact transport")
        try:
            encoded_body = transport["body_b64"]
            header_pairs = transport["headers"]
            recorded_url = transport["request_url"]
        except KeyError as exc:
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} lacks required transport fields") from exc
        if (
            type(encoded_body) is not str
            or type(recorded_url) is not str
            or (expected_url is not None and recorded_url != audited_url(expected_url).value)
        ):
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has incomplete or divergent transport")
        if type(header_pairs) not in (tuple, list):
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} lacks ordered headers")
        headers: list[tuple[str, str]] = []
        for pair in header_pairs:
            if type(pair) not in (tuple, list) or len(pair) != 2 or type(pair[0]) is not str or type(pair[1]) is not str:
                raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has invalid headers")
            name, value = pair
            if (
                not name.isascii()
                or not value.isascii()
                or name.lower() == "content-encoding"
                or (
                    name.lower() != "link"
                    and self._filter_response_headers(httpx.Headers([pair])) != AuditedHeaders(((name.lower(), value),), True)
                )
            ):
                raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has unsafe transport headers")
            headers.append((name, value))
        try:
            body = base64.b64decode(encoded_body, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has invalid body encoding") from exc
        if body_size is not None and len(body) != body_size:
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has inconsistent body size")
        if audited_url(recorded_url).hidden:
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has unsafe transport URL")
        request = httpx.Request(method, recorded_url, headers=request_headers)
        response = httpx.Response(status_code, headers=headers, content=body, request=request)
        if body and has_no_content(response):
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has unexpected content")
        response.headers = httpx.Headers(headers)
        # Reuse the parse of the links during replay.
        if "link" in response.headers and not self._filter_response_headers(response.headers, response=response).exact:
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has unsafe transport headers")
        if redirect_hop:
            status, error = _redirect_hop_verdict(status_code, self._audit_policy)
            expected_error = error.to_dict() if error is not None else None
            if evidence.status is not status or canonical_json(evidence.error_data) != canonical_json(expected_error):
                raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has contradictory status")
        return response

    def _record_replayed_response(
        self,
        evidence: ReplayCallEvidence,
        response: httpx.Response,
        *,
        response_classifier: ResponseClassifier,
        call_index: int,
        full_url: str,
        request_payload: CallPayload,
        token_id: str | None = None,
    ) -> Call:
        status, error, failure = _response_verdict(response, response_classifier, policy=self._audit_policy)
        if failure is None and (
            evidence.status is not status
            or canonical_json(evidence.error_data) != canonical_json(None if error is None else error.to_dict())
        ):
            raise AuditIntegrityError(f"HTTP replay call {evidence.source_call_id} has contradictory usable-response classification")
        recorded_error = RawCallPayload(evidence.error_data) if evidence.error_data is not None else None
        return self._record_and_emit(
            call_index=call_index,
            full_url=full_url,
            request_data=request_payload.to_dict(),
            response_data=evidence.response_data,
            error_data=error if failure is not None else recorded_error,
            latency_ms=evidence.latency_ms,
            limiter_wait_ms=evidence.limiter_wait_ms,
            call_status=status,
            request_payload=request_payload,
            response_payload=RawCallPayload(evidence.response_data or {}),
            token_id_override=token_id,
            source_call_id=evidence.source_call_id,
            classifier_failure=failure,
        )

    def _replay_request(
        self,
        *,
        timing: CallTiming,
        method: str,
        full_url: str,
        request_dto: HTTPCallRequest,
        request_headers: dict[str, str],
        params: dict[str, str | int | float] | None,
        call_index: int,
        token_id: str | None,
        response_classifier: ResponseClassifier,
        response_admission: Callable[[CallPayload, bytes], bool] | None = None,
    ) -> httpx.Response:
        session = self._call_mode_session
        if session is None or session.mode is not RunMode.REPLAY:
            raise AuditIntegrityError("HTTP replay requested without a replay session")
        if self._archived_auth_for_replay:
            raise AuditIntegrityError("Archived HTTP credential replay requires the SSRF-safe request path")
        request_data = request_dto.to_dict()
        evidence = session.replay_call(
            call_type=CallType.HTTP,
            request_data=request_data,
            current_state_id=self._state_id,
            current_operation_id=self._operation_id,
            current_call_index=call_index,
        )
        expected_url = str(httpx.Request(method, full_url, params=params).url)
        recorded_failure = _admit_replay_request(
            evidence, request=httpx.Request(method, expected_url), request_headers=request_headers, timing=timing
        )
        if recorded_failure is not None:
            transport_failure, recorded_error = recorded_failure
            failure_payload = recorded_error
            if response_admission is not None and not response_admission(failure_payload, b""):
                raise AuditIntegrityError("HTTP replay error violates the current audit admission policy")
            self._record_and_emit(
                call_index=call_index,
                full_url=full_url,
                request_data=request_data,
                response_data=evidence.response_data,
                error_data=failure_payload,
                latency_ms=evidence.latency_ms,
                limiter_wait_ms=evidence.limiter_wait_ms,
                call_status=evidence.status,
                request_payload=request_dto,
                response_payload=RawCallPayload(evidence.response_data) if evidence.response_data is not None else None,
                token_id_override=token_id,
                source_call_id=evidence.source_call_id,
            )
            if isinstance(transport_failure, InvalidHTTPHeaderValue):
                reject_http_header()
            raise transport_failure
        response = self._restore_replay_response(evidence, method=method, expected_url=expected_url, request_headers=request_headers)
        if response_admission is not None:
            candidate, _ = self._build_response_payload(response, full_url)
            archived = HTTPCallResponse(
                status_code=response.status_code,
                headers={},
                body_size=len(response.content),
                body=evidence.response_data,
            )
            if (
                not response_admission(candidate, response.content)
                or not response_admission(archived, b"")
                or (evidence.error_data is not None and not response_admission(RawCallPayload(evidence.error_data), b""))
            ):
                raise AuditIntegrityError("HTTP replay response violates the current audit admission policy")
        self._record_replayed_response(
            evidence,
            response,
            response_classifier=response_classifier,
            call_index=call_index,
            full_url=full_url,
            request_payload=request_dto,
            token_id=token_id,
        )
        return response

    def _replay_ssrf_request(
        self,
        *,
        timing: CallTiming,
        method: str,
        request: SSRFSafeRequest,
        logical_request_url: str,
        request_dto: HTTPCallRequest,
        request_headers: dict[str, str],
        params: dict[str, str | int | float] | None,
        call_index: int,
        follow_redirects: bool,
        max_redirects: int,
        allowed_origins: Sequence[HTTPOrigin],
        bound_header_origin: HTTPOrigin | None,
        response_classifier: ResponseClassifier,
    ) -> tuple[httpx.Response, str, Call]:
        session = self._call_mode_session
        if session is None or session.mode is not RunMode.REPLAY:
            raise AuditIntegrityError("SSRF-safe HTTP replay requested without a replay session")
        request_data = request_dto.to_dict()
        replay_request_data: Mapping[str, Any] = request_data
        audit_request_data = request_data
        audit_request_payload: CallPayload = request_dto
        archived_request_id: str | None = None
        if self._archived_auth_for_replay:
            archived = session.archived_call_request(
                call_type=CallType.HTTP,
                current_state_id=self._state_id,
                current_operation_id=self._operation_id,
                current_call_index=call_index,
            )
            archived_request_data = {key: deep_thaw(value) for key, value in archived.request_data.items()}
            if "headers" not in archived_request_data or "headers" not in request_data:
                raise AuditIntegrityError("Archived HTTP request has no headers")
            archived_headers = archived_request_data["headers"]
            current_headers = request_data["headers"]
            if type(archived_headers) is not dict or type(current_headers) is not dict:
                raise AuditIntegrityError("Archived HTTP request has invalid headers")
            archived_auth = [(key, value) for key, value in archived_headers.items() if type(key) is str and key.lower() == "authorization"]
            if len(archived_auth) != 1 or any(type(key) is str and key.lower() == "authorization" for key in current_headers):
                raise AuditIntegrityError("Archived HTTP request has ambiguous credential identity")
            fingerprint = archived_auth[0][1]
            if type(fingerprint) is not str or _FINGERPRINTED_AUTH.fullmatch(fingerprint) is None:
                raise AuditIntegrityError("Archived HTTP credential has no trusted fingerprint")
            comparable = dict(archived_request_data)
            comparable["headers"] = {key: value for key, value in archived_headers.items() if key != archived_auth[0][0]}
            if comparable != request_data:
                raise AuditIntegrityError("Current HTTP request differs from archived non-auth fields")
            replay_request_data = archived_request_data
            archived_request_id = archived.source_call_id
            audit_request_data = {
                **archived_request_data,
                "replay_credential_origin": {
                    "source_run_id": session.source_run_id,
                    "source_call_id": archived.source_call_id,
                    "identity": "archived_fingerprint",
                },
            }
            audit_request_payload = RawCallPayload(audit_request_data)
        evidence = session.replay_call(
            call_type=CallType.HTTP,
            request_data=replay_request_data,
            current_state_id=self._state_id,
            current_operation_id=self._operation_id,
            current_call_index=call_index,
        )
        if archived_request_id is not None and evidence.source_call_id != archived_request_id:
            raise AuditIntegrityError("Archived HTTP credential does not belong to the replayed source call")
        recorded_failure = _admit_replay_request(
            evidence, request=httpx.Request(method, request.connection_url, params=params), request_headers=request_headers, timing=timing
        )
        if recorded_failure is not None:
            transport_failure, recorded_error = recorded_failure
            self._record_and_emit(
                call_index=call_index,
                full_url=str(httpx.Request(method, request.original_url, params=params).url),
                request_data=audit_request_data,
                response_data=evidence.response_data,
                error_data=recorded_error,
                latency_ms=evidence.latency_ms,
                limiter_wait_ms=evidence.limiter_wait_ms,
                call_status=evidence.status,
                request_payload=audit_request_payload,
                response_payload=RawCallPayload(evidence.response_data) if evidence.response_data is not None else None,
                source_call_id=evidence.source_call_id,
            )
            if self._audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1 and isinstance(transport_failure, LimiterWaitExceeded):
                raise HTTPPolicyError("limiter_wait_exceeded", limiter_refusal=transport_failure)
            if isinstance(transport_failure, InvalidHTTPHeaderValue):
                reject_http_header()
            raise transport_failure
        payload = evidence.response_data
        if payload is None or "transport" not in payload:
            raise AuditIntegrityError(f"SSRF-safe HTTP replay call {evidence.source_call_id} lacks transport")
        transport = payload["transport"]
        if type(transport) not in (dict, MappingProxyType):
            raise AuditIntegrityError(f"SSRF-safe HTTP replay call {evidence.source_call_id} lacks transport")
        raw_hops = transport["redirect_hops"] if "redirect_hops" in transport else ()
        redirect_count = payload["redirect_count"] if "redirect_count" in payload else 0
        if type(redirect_count) is not int or type(raw_hops) not in (tuple, list) or redirect_count != len(raw_hops):
            raise AuditIntegrityError(f"SSRF-safe HTTP replay call {evidence.source_call_id} has incomplete redirects")
        if (not follow_redirects and redirect_count) or redirect_count > max_redirects:
            raise AuditIntegrityError(f"SSRF-safe HTTP replay call {evidence.source_call_id} exceeds requested redirect policy")
        pending_hops: list[tuple[int, ReplayCallEvidence, Mapping[str, Any]]] = []
        first_hop_url: str | None = None
        next_hop_url: str | None = None
        last_hop_url: str | None = None
        last_hop_transport_url: str | None = None
        redirect_limit = _recorded_redirect_limit(evidence, request=httpx.Request(method, request.connection_url, params=params))
        # The failure which ended the chain, and the error which the parent must have recorded for it.
        failure: Exception | None = redirect_limit
        failure_evidence = evidence.error_data
        if redirect_limit is not None and redirect_count != max_redirects:
            raise AuditIntegrityError("Contradictory HTTP redirect limit")
        for hop_number, raw_hop in enumerate(raw_hops, start=1):
            if type(raw_hop) not in (dict, MappingProxyType):
                raise AuditIntegrityError("SSRF-safe HTTP replay has malformed redirect evidence")
            if set(raw_hop) not in ({"request", "response"}, {"request", "error"}):
                raise AuditIntegrityError("SSRF-safe HTTP replay has missing redirect payloads")
            hop_request = raw_hop["request"]
            if type(hop_request) not in (dict, MappingProxyType):
                raise AuditIntegrityError("SSRF-safe HTTP replay has missing redirect payloads")
            hop_index = self._next_call_index()
            hop_evidence = session.replay_call(
                call_type=CallType.HTTP_REDIRECT,
                request_data=hop_request,
                current_state_id=self._state_id,
                current_operation_id=self._operation_id,
                current_call_index=hop_index,
            )
            if "method" not in hop_request or hop_request["method"] != "GET":
                raise AuditIntegrityError(f"SSRF-safe HTTP replay hop {hop_evidence.source_call_id} lacks required fields")
            if "url" not in hop_request:
                raise AuditIntegrityError(f"SSRF-safe HTTP replay hop {hop_evidence.source_call_id} lacks logical URL")
            archived_hop_url = hop_request["url"]
            if type(archived_hop_url) is not str:
                raise AuditIntegrityError(f"SSRF-safe HTTP replay hop {hop_evidence.source_call_id} lacks logical URL")
            if hop_number == 1:
                first_hop_url = archived_hop_url
            elif archived_hop_url != next_hop_url:
                raise AuditIntegrityError("Inconsistent retained redirect destination")
            hop_response = hop_evidence.response_data
            if "error" in raw_hop:
                if (
                    hop_number != redirect_count
                    or "hop_number" not in hop_request
                    or type(hop_request["hop_number"]) is not int
                    or hop_request["hop_number"] != hop_number
                    or canonical_json(hop_evidence.error_data) != canonical_json(raw_hop["error"])
                ):
                    raise AuditIntegrityError("Invalid retained redirect refusal")
                hop_failure = _recorded_transport_failure(hop_evidence, request=httpx.Request("GET", archived_hop_url))
                if hop_failure is None or type(hop_failure[0]) is InvalidHTTPHeaderValue:
                    raise AuditIntegrityError("Invalid retained redirect refusal")
                failure, failure_evidence = hop_failure[0], hop_evidence.error_data
            # A refused target was never requested. Its record already says which check refused it.
            if type(failure) not in (SSRFBlockedError, NetworkError):
                validate_allowed_http_origin(archived_hop_url, allowed_origins)
                if bound_header_origin is not None:
                    validate_allowed_http_origin(archived_hop_url, (bound_header_origin,))
            if "error" not in raw_hop:
                if hop_response is None or hop_response != raw_hop["response"]:
                    raise AuditIntegrityError(f"SSRF-safe HTTP replay hop {hop_evidence.source_call_id} differs from parent archive")
                if "transport" not in hop_response:
                    raise AuditIntegrityError(f"SSRF-safe HTTP replay hop {hop_evidence.source_call_id} lacks required fields")
                hop_transport = hop_response["transport"]
                if type(hop_transport) not in (dict, MappingProxyType) or "request_url" not in hop_transport:
                    raise AuditIntegrityError(f"SSRF-safe HTTP replay hop {hop_evidence.source_call_id} lacks transport URL")
                hop_url = hop_transport["request_url"]
                if type(hop_url) is not str:
                    raise AuditIntegrityError(f"SSRF-safe HTTP replay hop {hop_evidence.source_call_id} lacks transport URL")
                last_hop_url = archived_hop_url
                last_hop_transport_url = hop_url
                restored_hop = self._restore_replay_response(
                    hop_evidence, method="GET", expected_url=hop_url, request_headers=request_headers, redirect_hop=True
                )
                if hop_number < redirect_count or redirect_limit is not None:
                    next_hop_url = _replayed_redirect_target(restored_hop, archived_hop_url)
                elif "status_code" not in payload or restored_hop.status_code != payload["status_code"]:
                    raise AuditIntegrityError("HTTP redirect final status differs from the parent")
                elif hop_evidence.status is CallStatus.ERROR and (
                    evidence.status is not CallStatus.ERROR
                    or canonical_json(evidence.error_data) != canonical_json(hop_evidence.error_data)
                ):
                    raise AuditIntegrityError("HTTP redirect final error differs from the parent")
            hop_audit_request: Mapping[str, Any] = hop_request
            if self._archived_auth_for_replay:
                if "headers" not in hop_request:
                    raise AuditIntegrityError(f"SSRF-safe HTTP replay hop {hop_evidence.source_call_id} has no headers")
                hop_headers = hop_request["headers"]
                if type(hop_headers) not in (dict, MappingProxyType):
                    raise AuditIntegrityError(f"SSRF-safe HTTP replay hop {hop_evidence.source_call_id} has invalid headers")
                hop_auth = [(key, value) for key, value in hop_headers.items() if type(key) is str and key.lower() == "authorization"]
                if len(hop_auth) > 1 or (
                    hop_auth and (type(hop_auth[0][1]) is not str or _FINGERPRINTED_AUTH.fullmatch(hop_auth[0][1]) is None)
                ):
                    raise AuditIntegrityError(f"SSRF-safe HTTP replay hop {hop_evidence.source_call_id} has invalid credential evidence")
                if hop_auth:
                    hop_audit_request = {
                        **hop_request,
                        "replay_credential_origin": {
                            "source_run_id": session.source_run_id,
                            "source_call_id": hop_evidence.source_call_id,
                            "identity": "archived_fingerprint",
                        },
                    }
            pending_hops.append((hop_index, hop_evidence, hop_audit_request))
        if "logical_url" not in transport or "request_url" not in transport:
            raise AuditIntegrityError(f"SSRF-safe HTTP replay call {evidence.source_call_id} lacks redirect URLs")
        logical_url = transport["logical_url"]
        if type(logical_url) is not str:
            raise AuditIntegrityError(f"SSRF-safe HTTP replay call {evidence.source_call_id} lacks logical URL")
        validate_allowed_http_origin(logical_url, allowed_origins)
        if audited_url(logical_url).hidden:
            raise AuditIntegrityError(f"SSRF-safe HTTP replay call {evidence.source_call_id} has unsafe logical URL")
        # A failed chain has no final response. The parent retained the
        # initial redirect, with each completed hop archived independently.
        initial_response = redirect_count == 0 or failure is not None
        if initial_response and not _is_same_address(logical_url, logical_request_url):
            raise AuditIntegrityError(f"SSRF-safe HTTP replay call {evidence.source_call_id} changed URL")
        if not initial_response and (logical_url != last_hop_url or transport["request_url"] != last_hop_transport_url):
            raise AuditIntegrityError(f"SSRF-safe HTTP replay call {evidence.source_call_id} has inconsistent final redirect")
        expected_url = str(httpx.Request(method, request.connection_url, params=params).url) if initial_response else None
        response = self._restore_replay_response(
            evidence, method=method if initial_response else "GET", expected_url=expected_url, request_headers=request_headers
        )
        if type(failure) is LimiterWaitExceeded:
            failure_evidence = _redirect_refusal_error(response.status_code).to_dict()
        if failure is not None and (
            evidence.status is not CallStatus.ERROR
            or canonical_json(evidence.error_data) != canonical_json(failure_evidence)
            or _replayed_redirect_target(response, logical_url) != first_hop_url
        ):
            raise AuditIntegrityError("Contradictory HTTP redirect refusal")

        # A later malformed refusal or inconsistent parent invalidates the
        # chain. Validate every hop before writing any of its replay records.
        for hop_index, hop_evidence, hop_audit_request in pending_hops:
            self._record_call(
                call_index=hop_index,
                call_type=CallType.HTTP_REDIRECT,
                status=hop_evidence.status,
                request_data=RawCallPayload(hop_audit_request),
                response_data=RawCallPayload(hop_evidence.response_data) if hop_evidence.response_data is not None else None,
                error=RawCallPayload(hop_evidence.error_data) if hop_evidence.error_data is not None else None,
                latency_ms=hop_evidence.latency_ms,
                limiter_wait_ms=hop_evidence.limiter_wait_ms,
                source_call_id=hop_evidence.source_call_id,
            )
        if failure is not None:
            self._record_and_emit(
                call_index=call_index,
                full_url=logical_url,
                request_data=audit_request_data,
                response_data=payload,
                error_data=RawCallPayload(evidence.error_data or {}),
                latency_ms=evidence.latency_ms,
                limiter_wait_ms=evidence.limiter_wait_ms,
                call_status=evidence.status,
                request_payload=audit_request_payload,
                response_payload=RawCallPayload(payload),
                source_call_id=evidence.source_call_id,
            )
            raise failure
        response.extensions[LOGICAL_URL_EXTENSION] = logical_url
        call = self._record_replayed_response(
            evidence,
            response,
            response_classifier=response_classifier,
            call_index=call_index,
            full_url=logical_url,
            request_payload=audit_request_payload,
        )
        return response, logical_url, call

    def _emit_telemetry_after_audit(
        self,
        *,
        provider: str,
        call_status: CallStatus,
        latency_ms: float | None,
        limiter_wait_ms: float | None,
        request_data: Mapping[str, Any],
        response_data: Mapping[str, Any] | None,
        request_payload: CallPayload,
        response_payload: CallPayload | None = None,
        token_id_override: str | None = None,
        call_type_label: str,
    ) -> None:
        """Emit HTTP telemetry after audit recording, crashing on programmer bugs."""

        effective_token_id = token_id_override if token_id_override is not None else self._telemetry_token_id()
        try:
            self._telemetry_emit(
                ExternalCallCompleted(
                    timestamp=datetime.now(UTC),
                    run_id=self._run_id,
                    call_type=CallType.HTTP,
                    provider=provider,
                    status=call_status,
                    latency_ms=latency_ms,
                    limiter_wait_ms=limiter_wait_ms,
                    state_id=self._telemetry_state_id(),
                    operation_id=self._telemetry_operation_id(),
                    token_id=effective_token_id,
                    request_hash=stable_hash(request_data),
                    response_hash=stable_hash(response_data) if response_data else None,
                    request_payload=request_payload,
                    response_payload=response_payload,
                    token_usage=None,
                )
            )
        except contract_errors.TIER_1_ERRORS:
            raise  # System bugs and audit integrity violations must crash
        except (TypeError, AttributeError, KeyError, NameError):
            raise  # Programming errors must crash
        except Exception as tel_err:
            logger.warning(
                "telemetry_emit_failed",
                error=str(tel_err),
                error_type=type(tel_err).__name__,
                run_id=self._run_id,
                state_id=self._telemetry_state_id(),
                operation_id=self._telemetry_operation_id(),
                call_type=call_type_label,
                exc_info=True,
            )

    def _verify_redirect_call(
        self,
        *,
        call: Call,
        call_index: int,
        request_data: HTTPCallRequest,
        status: CallStatus,
        response_data: HTTPCallResponse | None = None,
        error_data: HTTPCallError | None = None,
    ) -> None:
        session = self._call_mode_session
        if session is None or session.mode is not RunMode.VERIFY:
            return
        session.verify_call(
            call_type=CallType.HTTP_REDIRECT,
            request_data=request_data.to_dict(),
            current_state_id=self._state_id,
            current_operation_id=self._operation_id,
            current_call_index=call_index,
            current_call_id=call.call_id,
            live_status=status,
            live_response_data=response_data.to_dict() if response_data is not None else None,
            live_error_data=error_data.to_dict() if error_data is not None else None,
        )

    def _admit_verify_call(self, *, call_type: CallType, request_data: Mapping[str, Any], call_index: int) -> None:
        session = self._call_mode_session
        if session is None or session.mode is not RunMode.VERIFY:
            return
        session.admit_verify_call(
            call_type=call_type,
            request_data=request_data,
            current_state_id=self._state_id,
            current_operation_id=self._operation_id,
            current_call_index=call_index,
        )

    def _build_response_payload(
        self,
        response: httpx.Response,
        full_url: str,
        *,
        redirect_count: int = 0,
        logical_url: str | None = None,
        redirect_hops: tuple[HTTPRedirectReplayHop, ...] = (),
    ) -> tuple[HTTPCallResponse, dict[str, Any]]:
        """Build typed and dict response payloads from an HTTP response."""
        decoded_body: HTTPDecodedBodyEvidence | None = None
        deadline: HTTPDeadline | None = None
        if self._audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1:
            capture = response.extensions["elspeth_decoded_body"]
            if not isinstance(capture, HTTPDecodedBodyEvidence):
                raise contract_errors.FrameworkBugError("HTTP decoded capture has invalid owned type")
            decoded_body = capture
            budget = response.extensions["elspeth_http_deadline"]
            if not isinstance(budget, HTTPDeadline):
                raise contract_errors.FrameworkBugError("HTTP deadline has invalid owned type")
            deadline = budget
        expired = False
        invalid_representation = False
        try:
            if deadline is not None:
                deadline.remaining()
            response_body = self._parse_response_body(response, full_url)
            if deadline is not None:
                # Parsed external JSON must fit the audit's canonical wire
                # domain before any DTO, hash, telemetry or rendered failure.
                try:
                    canonical_json(response_body)
                except (ValueError, UnicodeError):
                    invalid_representation = True
                deadline.remaining()
        except HTTPDeadlineExceeded:
            expired = True
        if expired:
            if decoded_body is None:
                raise contract_errors.FrameworkBugError("Expired HTTP parse has no body evidence")
            incomplete = HTTPDecodedBodyEvidence(decoded_body.body_b64, decoded_body.decoded_size, False, "deadline_exceeded")
            payload = HTTPCallResponse(
                response.status_code,
                self._audit_headers(response),
                body_size=len(response.content),
                body={"_incomplete": True, "_error": "deadline_exceeded"},
                decoded_body=incomplete,
            )
            raise HTTPPolicyError("deadline_exceeded", response_payload=payload)
        if invalid_representation:
            payload = HTTPCallResponse(
                response.status_code,
                self._audit_headers(response),
                body_size=len(response.content),
                decoded_body=decoded_body,
            )
            raise HTTPResponseBodyRefused(reason=ResponseRefusedReason.JSON_CANONICAL_LIMIT, response_payload=payload)
        response_dto = HTTPCallResponse(
            status_code=response.status_code,
            headers=self._audit_headers(response),
            body_size=len(response.content),
            body=response_body,
            redirect_count=redirect_count,
            transport=self._build_replay_transport(response, logical_url=logical_url, redirect_hops=redirect_hops),
            decoded_body=decoded_body,
        )
        return response_dto, response_dto.to_dict()

    def _build_replay_transport(
        self, response: httpx.Response, *, logical_url: str | None = None, redirect_hops: tuple[HTTPRedirectReplayHop, ...] = ()
    ) -> HTTPResponseTransport | None:
        """Keep exact observable bytes and headers only when audit-safe.

        The audit records the received headers. Replay pairs the decoded
        bytes with the headers observed by the caller. Both views must be
        safe to retain, and the observable bytes must require no decoding.
        """
        if type(response.headers) is not httpx.Headers:
            return None
        if any(hop.response is not None and hop.response.transport is None for hop in redirect_hops):
            return None
        if "content-encoding" in response.headers:
            return None
        if not self._filter_response_headers(_received_headers(response), response=response).exact:
            return None
        observed = self._filter_response_headers(response.headers, response=response)
        if not observed.exact:
            return None
        try:
            request_url = str(response.request.url)
        except RuntimeError:
            # A test or custom transport can return a response without its
            # originating request. Audit the response, but it cannot be
            # reconstructed exactly for replay without that URL.
            return None
        try:
            request_address = audited_url(request_url)
            logical_address = audited_url(logical_url) if logical_url is not None else None
            if request_address.hidden or (logical_address is not None and logical_address.hidden):
                return None
        except (ValueError, UnicodeError, contract_errors.FrameworkBugError):
            return None
        return HTTPResponseTransport(
            body_b64=base64.b64encode(response.content).decode("ascii"),
            headers=observed.fields,
            request_url=request_address.value,
            logical_url=None if logical_address is None else logical_address.value,
            redirect_hops=redirect_hops,
        )

    def _consume_response(
        self, response: httpx.Response, *, known_sent_values: KnownSentValues = NO_KNOWN_SENT_VALUES, deadline: HTTPDeadline | None = None
    ) -> httpx.Response:
        """Apply the same representation checks to both audit policies."""
        policy_capture = self._audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1
        if policy_capture and (deadline is None or self._max_response_body_bytes is None):
            raise contract_errors.FrameworkBugError("Power Automate HTTP requires a deadline and body cap")
        reader = _ResponseBodyReader(
            response=response,
            audit_headers=self._audit_headers,
            policy=self._audit_policy,
            deadline=deadline,
            decoded_cap=self._max_response_body_bytes,
            encoded_cap=self._max_encoded_response_bytes,
            ratio=self._max_decompression_ratio,
            known_sent_values=self._known_sent_values.combined(known_sent_values),
        )
        failure: HTTPFailureCode | None = None
        try:
            reader.read()
        except HTTPResponseBodyRefused:
            raise
        except httpx.HTTPError as error:
            if not policy_capture:
                if isinstance(error, HTTPDeadlineExceeded):
                    raise httpx.ReadTimeout("HTTP response exceeded the remaining deadline", request=response.request) from error
                raise
            failure = _policy_failure_code(error)
        if failure is not None:
            raise HTTPPolicyError(failure, response_payload=reader.incomplete_payload(failure))

        extensions = {**response.extensions, "elspeth_received_headers": response.headers}
        if policy_capture:
            extensions["elspeth_decoded_body"] = reader.evidence()
            extensions["elspeth_http_deadline"] = deadline
        # Install the observable headers after HTTPX has read the decoded
        # bytes. This prevents a second decode and a synthetic Content-Length
        # on chunked responses. HEAD and 304 describe another representation.
        headers = httpx.Headers(response.headers)
        if "content-encoding" in headers:
            del headers["content-encoding"]
        if "content-length" in headers and not has_no_content(response):
            headers["content-length"] = str(len(reader.captured))
        decoded = httpx.Response(response.status_code, content=bytes(reader.captured), request=response.request, extensions=extensions)
        decoded.headers = headers
        return decoded

    def _request_with_optional_body_cap(
        self,
        client: httpx.Client,
        method: str,
        full_url: str,
        *,
        headers: dict[str, str],
        timeout: float | None = None,
        json: Mapping[str, Any] | None = None,
        form: tuple[tuple[str, str], ...] | None = None,
        multipart_body: bytes | None = None,
        params: dict[str, str | int | float] | None = None,
        extensions: dict[str, str] | None = None,
        deadline: HTTPDeadline | None = None,
        known_sent_values: KnownSentValues = NO_KNOWN_SENT_VALUES,
    ) -> httpx.Response:
        """Stream both capped and uncapped responses through the same completeness checks."""
        request_kwargs: dict[str, Any] = {"headers": headers}
        if timeout is not None:
            request_kwargs["timeout"] = timeout
        if multipart_body is not None:
            request_kwargs["content"] = multipart_body
        elif form is not None:
            request_kwargs["content"] = encode_urlencoded_form(form)
        elif json is not None or method == "POST":
            request_kwargs["json"] = json
        if params is not None or method == "GET":
            request_kwargs["params"] = params
        if extensions is not None:
            request_kwargs["extensions"] = extensions

        try:
            with client.stream(method, full_url, **request_kwargs) as stream:
                return self._consume_response(stream, deadline=deadline, known_sent_values=known_sent_values)
        except httpx.RequestError as caught:
            known = self._known_sent_values.combined(known_sent_values)
            caught.args = (known.replaced_text(safe_http_error_text(str(caught))),)
            raise

    def _execute_request(
        self,
        *,
        timing: CallTiming | None = None,
        begin_completion: Callable[[], None] | None = None,
        method: str,
        url: str,
        response_classifier: ResponseClassifier,
        headers: dict[str, str] | None,
        timeout: float | None,
        json: Mapping[str, Any] | None = None,
        params: dict[str, str | int | float] | None = None,
        audit_request_metadata: Mapping[str, Any] | None = None,
        audit_json: Mapping[str, Any] | None = None,
        response_admission: Callable[[CallPayload, bytes], bool] | None = None,
        token_id: str | None = None,
        known_sent_values: KnownSentValues = NO_KNOWN_SENT_VALUES,
    ) -> httpx.Response:
        """Execute an HTTP request with audit recording and telemetry.

        Shared implementation for post() and get(). Handles URL resolution,
        header merging, response parsing, audit recording, and telemetry.

        Args:
            method: HTTP method ("POST" or "GET")
            url: URL path (appended to base_url if configured)
            response_classifier: Required service verdict for an admitted 2xx response.
            headers: Additional headers for this request
            timeout: Total-deadline override in seconds (uses client default if None)
            json: JSON body (POST only)
            params: Query parameters (GET only)
            audit_request_metadata: Audit-only metadata to include in the
                recorded request payload without sending it to the remote
                service.
            audit_json: Explicit audit projection of the JSON body. When
                supplied, all recording, telemetry and replay/verify matching
                use this projection; only the original json is sent remotely.
            response_admission: Optional policy checked against complete
                response and error candidates before audit, telemetry or replay recording.
            token_id: Per-call token_id for telemetry (overrides client default).
                Used by batch transforms where one client serves multiple tokens.

        Returns:
            httpx.Response object

        Raises:
            httpx.HTTPError: For network/HTTP errors
        """
        timing = _begin_request_timing(timing)
        _require_response_classifier(response_classifier)
        if self._audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1:
            raise contract_errors.FrameworkBugError("Power Automate HTTP policy requires IP-pinned requests")
        if self._semantic_managed_identity_verify:
            raise AuditIntegrityError("Managed identity verify requires the SSRF-safe request path")
        call_index = self._next_call_index()

        full_url = self._resolve_url(url)
        merged_headers = {**self._default_headers, **(headers or {})}
        effective_timeout = timeout if timeout is not None else self._timeout

        # Build request DTO for audit trail — dataclass handles method-specific
        # field inclusion via to_dict() (POST includes json, GET includes params).
        # DTO stays alive for typed telemetry payload; dict form used for Landscape hashing.
        request_dto = HTTPCallRequest(
            method=method,
            url=_fingerprint_url(full_url),
            headers=self._filter_request_headers(merged_headers),
            json=json if audit_json is None else audit_json,
            params=_fingerprint_params(params, request_url=full_url),
            audit_metadata=audit_request_metadata,
        )
        request_data = request_dto.to_dict()

        if self._call_mode_session is not None and self._call_mode_session.mode is RunMode.REPLAY:
            return self._replay_request(
                timing=timing,
                method=method,
                full_url=full_url,
                request_dto=request_dto,
                request_headers=merged_headers,
                params=params,
                call_index=call_index,
                token_id=token_id,
                response_admission=response_admission,
                response_classifier=response_classifier,
            )

        self._admit_verify_call(call_type=CallType.HTTP, request_data=request_data, call_index=call_index)

        response: httpx.Response | None = None
        dispatch = _HTTPDispatch()

        try:
            self._acquire_rate_limit(timing=timing)
            if self._client is None:
                with self._client_init_lock:
                    if self._client is None:
                        if self._call_mode_session is None or self._call_mode_session.mode is not RunMode.VERIFY:
                            raise AuditIntegrityError("HTTP client absent outside admitted verify mode")
                        self._client = deadline_bound_client(timeout=self._timeout)
            client = self._client
            if client is None:
                raise AuditIntegrityError("HTTP client absent after verify admission")
            dispatch.begin(self, call_index, request_dto, merged_headers, begin_completion=begin_completion)
            # Dispatch to the correct httpx method. The scope makes the
            # timeout the request's total wall time, body read included.
            with http_deadline_scope(effective_timeout) as deadline, timing.provider_call():
                response = self._request_with_optional_body_cap(
                    client,
                    method,
                    full_url,
                    json=json,
                    params=params,
                    headers=merged_headers,
                    timeout=effective_timeout,
                    deadline=deadline,
                    known_sent_values=known_sent_values,
                )
        except InvalidHTTPHeaderValue:
            self._record_header_refusal(call_index, request_dto, timing, token_id=token_id, pending=dispatch.pending)
            raise
        except Exception as e:
            if dispatch.publishing:
                raise
            response_payload: HTTPCallResponse | None = None
            response_data: Mapping[str, Any] | None = None
            error_payload = _http_error_evidence(e)
            error_refusal: HTTPResponseAuditRejectedError | None = None
            if isinstance(e, HTTPResponseBodyRefused):
                response_payload = e.response_payload
                response_data = e.response_data
                if response_admission is not None and not response_admission(response_payload, b""):
                    bounded_refusal = HTTPResponseAuditRejectedError(response_payload)
                    response_payload = bounded_refusal.response_payload
                    response_data = bounded_refusal.response_data

            if response_admission is not None and not response_admission(error_payload, b""):
                error_refusal = HTTPResponseAuditRejectedError()
                error_payload = HTTPCallError(type=type(error_refusal).__name__, message=str(error_refusal))

            self._record_and_emit(
                pending=dispatch.pending,
                call_index=call_index,
                full_url=full_url,
                request_data=request_data,
                response_data=response_data,
                error_data=error_payload,
                latency_ms=timing.latency_ms,
                limiter_wait_ms=timing.limiter_wait_ms,
                call_status=CallStatus.ERROR,
                request_payload=request_dto,
                response_payload=response_payload,
                token_id_override=token_id,
            )

            if error_refusal is not None:
                raise error_refusal from e
            raise

        response_dto, _ = self._build_response_payload(response, full_url)
        refusal: HTTPResponseAuditRejectedError | None = None
        if response_admission is not None and not response_admission(response_dto, response.content):
            refusal = HTTPResponseAuditRejectedError(response_dto)
            assert refusal.response_payload is not None
            response_dto = refusal.response_payload

        response_data = response_dto.to_dict()

        classifier_failure: Exception | None = None
        error_data: HTTPCallError | None
        if refusal is not None:
            call_status = CallStatus.ERROR
            error_data = HTTPCallError(type=type(refusal).__name__, message=str(refusal))
        else:
            call_status, error_data, classifier_failure = _response_verdict(response, response_classifier, policy=self._audit_policy)

        self._record_and_emit(
            pending=dispatch.pending,
            call_index=call_index,
            full_url=full_url,
            request_data=request_data,
            response_data=response_data,
            error_data=error_data,
            latency_ms=timing.latency_ms,
            limiter_wait_ms=timing.limiter_wait_ms,
            call_status=call_status,
            request_payload=request_dto,
            response_payload=response_dto,
            token_id_override=token_id,
            classifier_failure=classifier_failure,
        )

        if refusal is not None:
            raise refusal
        return response

    def post(
        self,
        url: str,
        *,
        timing: CallTiming | None = None,
        begin_completion: Callable[[], None] | None = None,
        response_classifier: ResponseClassifier,
        json: Mapping[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        audit_request_metadata: Mapping[str, Any] | None = None,
        audit_json: Mapping[str, Any] | None = None,
        response_admission: Callable[[CallPayload, bytes], bool] | None = None,
        token_id: str | None = None,
        known_sent_values: KnownSentValues = NO_KNOWN_SENT_VALUES,
    ) -> httpx.Response:
        """Make POST request with automatic audit recording.

        Args:
            url: URL path (appended to base_url if configured)
            timing: Optional output for this call's dispatch and permit wait measurements.
            json: JSON body to send (optional)
            headers: Additional headers for this request
            timeout: Total wall-clock deadline in seconds for this request (uses client default if None)
            audit_request_metadata: Audit-only metadata to include in the
                recorded request payload without sending it to the remote
                service.
            audit_json: Explicit JSON audit projection, separate from the wire
                body. Used for recording, telemetry and replay/verify matching.
            response_admission: Refuse unsafe response and error payloads before recording
                them, while preserving admitted responses exactly.
            token_id: Per-call token_id for telemetry (overrides client default).
                Used by batch transforms where one client serves multiple tokens.

        Returns:
            httpx.Response object

        Raises:
            httpx.HTTPError: For network/HTTP errors
        """
        return self._execute_request(
            method="POST",
            begin_completion=begin_completion,
            timing=timing,
            url=url,
            response_classifier=response_classifier,
            headers=headers,
            timeout=timeout,
            json=json,
            audit_request_metadata=audit_request_metadata,
            audit_json=audit_json,
            response_admission=response_admission,
            token_id=token_id,
            known_sent_values=known_sent_values,
        )

    def get(
        self,
        url: str,
        *,
        timing: CallTiming | None = None,
        response_classifier: ResponseClassifier,
        headers: dict[str, str] | None = None,
        params: dict[str, str | int | float] | None = None,
        timeout: float | None = None,
        token_id: str | None = None,
        known_sent_values: KnownSentValues = NO_KNOWN_SENT_VALUES,
    ) -> httpx.Response:
        """Make GET request with automatic audit recording.

        Args:
            url: URL path (appended to base_url if configured)
            timing: Optional output for this call's dispatch and permit wait measurements.
            headers: Additional headers for this request
            params: Query parameters to append to URL
            timeout: Total wall-clock deadline in seconds for this request (uses client default if None)
            token_id: Per-call token_id for telemetry (overrides client default).
                Used by batch transforms where one client serves multiple tokens.

        Returns:
            httpx.Response object

        Raises:
            httpx.HTTPError: For network/HTTP errors
        """
        return self._execute_request(
            method="GET",
            timing=timing,
            url=url,
            response_classifier=response_classifier,
            headers=headers,
            timeout=timeout,
            params=params,
            token_id=token_id,
            known_sent_values=known_sent_values,
        )

    def _run_before_send(self, before_send: Callable[[], None] | None) -> None:
        """Check dispatch authority after preparation, preserving owned bugs."""
        if before_send is not None:
            refused = False
            try:
                before_send()
            except contract_errors.TIER_1_ERRORS:
                raise
            except (InterruptedError, TypeError, AttributeError, KeyError, NameError):
                raise
            except Exception:
                if self._audit_policy is HTTPAuditPolicy.GENERIC:
                    raise
                refused = True
            if refused:
                raise HTTPPolicyError("authority_refused")

    def _send_ssrf_safe_request(
        self,
        client: httpx.Client,
        method: str,
        connection_url: str,
        *,
        headers: dict[str, str],
        extensions: dict[str, str] | None,
        json: Mapping[str, Any] | None,
        form: tuple[tuple[str, str], ...] | None,
        multipart_body: bytes | None,
        params: dict[str, str | int | float] | None,
        deadline: HTTPDeadline,
        follow_redirects: bool,
        logical_url: str,
        timing: CallTiming,
        before_send: Callable[[], None] | None,
        begin_dispatch: Callable[[], None],
        known_sent_values: KnownSentValues,
    ) -> httpx.Response:
        """Send one IP-pinned request with method-specific httpx handling.

        ``deadline`` is the request's scoped total deadline; the Power
        Automate policy's literal-IP transport is bound to the same one.
        """

        def send(transport: httpx.Client) -> httpx.Response:
            self._run_before_send(before_send)
            with deadline.publishing_request():
                begin_dispatch()
            with _refuse_invalid_redirect(), timing.provider_call():
                return self._request_with_optional_body_cap(
                    transport,
                    method,
                    connection_url,
                    json=json,
                    form=form,
                    multipart_body=multipart_body,
                    params=params,
                    headers=headers,
                    extensions=extensions,
                    deadline=deadline,
                    known_sent_values=known_sent_values,
                )

        if self._audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1:
            with deadline_bound_client(
                timeout=self._timeout,
                follow_redirects=False,
                trust_env=False,
                transport=DeadlineHTTPTransport(deadline),
                event_hooks={"response": [partial(_admit_raw_redirect_location, manual_follow=follow_redirects, logical_url=logical_url)]},
            ) as deadline_client:
                return send(deadline_client)
        return send(client)

    def request_ssrf_safe(
        self,
        method: str,
        request: SSRFSafeRequest,
        *,
        timing: CallTiming | None = None,
        response_classifier: ResponseClassifier,
        headers: dict[str, str] | None = None,
        fingerprinted_header_names: frozenset[str] = frozenset(),
        json: Mapping[str, Any] | None = None,
        form: tuple[tuple[str, str], ...] | None = None,
        multipart_body: bytes | None = None,
        multipart_metadata: MultipartMetadata | None = None,
        params: dict[str, str | int | float] | None = None,
        follow_redirects: bool = False,
        max_redirects: int = 10,
        allowed_ranges: Sequence[IPv4Network | IPv6Network] = (),
        allowed_origins: Sequence[HTTPOrigin] = (),
        verify_source_call_id: str | None = None,
        before_send: Callable[[], None] | None = None,
        known_sent_values: KnownSentValues = NO_KNOWN_SENT_VALUES,
    ) -> tuple[httpx.Response, str, Call]:
        """HTTP request with SSRF-safe IP pinning and redirect validation.

        Connects to the pre-validated IP in the SSRFSafeRequest, setting the
        Host header and TLS SNI to the original hostname. Each redirect hop
        is independently validated against the SSRF blocklist.

        Args:
            method: HTTP method to send for the initial request.
            request: SSRFSafeRequest from validate_url_for_ssrf()
            timing: Optional output for total dispatch time and the initial permit wait.
                Each redirect's permit wait is recorded on that hop.
            headers: Additional headers for this request
            json: JSON body for POST requests.
            params: Query parameters for the request.
            follow_redirects: Whether to follow HTTP redirects (default: False).
                Only a body-less GET may follow redirects; every hop is
                re-sent as a GET, so any other method or a body is refused.
            max_redirects: Maximum redirect hops when follow_redirects=True
            allowed_ranges: IP networks that may bypass the default SSRF
                blocklist when validating redirect targets. This must match
                the ranges used to create the initial SSRFSafeRequest so every
                redirect hop preserves the same caller-approved boundary.
            verify_source_call_id: Source HTTP call admitted before managed
                identity token acquisition in verify mode.

        Returns:
            Tuple of (httpx.Response, final hostname URL as string, Call).
            The hostname URL is the logical URL after all redirects —
            distinct from response.url which is IP-based due to SSRF pinning.
            When follow_redirects is False or no redirects occurred, this is
            the original request URL.
            The Call contains request_ref and response_ref blob hashes from
            the audit trail.

        Raises:
            httpx.HTTPError: For network/HTTP errors
            SSRFBlockedError: If redirect target resolves to blocked IP
        """
        timing = _begin_request_timing(timing)
        _require_response_classifier(response_classifier)
        method_upper = method.upper()
        if self._audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1 and follow_redirects:
            raise ValueError("Power Automate HTTP policy refuses redirects")
        if follow_redirects and (method_upper != "GET" or json is not None or form is not None or multipart_body is not None):
            # _follow_redirects_safe re-sends every hop as a body-less GET, so
            # following a redirect for any other request would silently answer
            # a POST/PUT (or drop its body on 307/308) with a GET response.
            raise ValueError("redirect following requires a body-less GET request")
        if form is not None:
            if method_upper != "POST" or json is not None or multipart_body is not None:
                raise ValueError("form requires POST without a JSON body")
            encode_urlencoded_form(form)
            if any(key.casefold() == "content-type" for key in (headers or {})):
                raise ValueError("form content type is controlled by AuditedHTTPClient")
        if (multipart_body is None) != (multipart_metadata is None):
            raise ValueError("multipart body and metadata must be supplied together")
        if multipart_metadata is not None:
            if method_upper != "POST" or json is not None or form is not None or follow_redirects:
                raise ValueError("multipart requires POST without another body or redirects")
            if type(multipart_body) is not bytes:
                raise ValueError("multipart body must be bytes")
            validate_multipart_form(multipart_body, multipart_metadata)
            if any(key.casefold() == "content-type" for key in (headers or {})):
                raise ValueError("multipart content type is controlled by AuditedHTTPClient")
        validate_allowed_http_origin(request.original_url, allowed_origins)
        if self._semantic_managed_identity_verify:
            if not verify_source_call_id:
                raise AuditIntegrityError("Managed identity verify requires a preflight source call")
            if follow_redirects:
                raise AuditIntegrityError("Managed identity verify does not support redirect following")
        elif verify_source_call_id is not None:
            raise AuditIntegrityError("Verify source call identity requires managed identity verify mode")
        call_index = self._next_call_index()

        merged_headers = {
            **self._default_headers,
            **(headers or {}),
            "Host": request.host_header,
        }
        bound_header_origin: HTTPOrigin | None = None
        if fingerprinted_header_names:
            bound_header_origin = (request.scheme, request.bare_hostname.lower(), request.port)
        if form is not None:
            merged_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"
        if multipart_metadata is not None:
            merged_headers["Content-Type"] = multipart_metadata.content_type

        connection_url = request.connection_url
        logical_request_url = str(httpx.Request(method_upper, request.original_url, params=params).url) if params else request.original_url
        effective_timeout = self._timeout

        # TLS SNI: use original hostname for certificate verification
        extensions: dict[str, str] = {}
        if request.scheme == "https":
            extensions["sni_hostname"] = request.sni_hostname

        # Record original URL and resolved IP in audit trail.
        # DTO stays alive for typed telemetry payload; dict form used for Landscape hashing.
        request_dto = HTTPCallRequest(
            method=method_upper,
            url=_fingerprint_url(request.original_url, honor_development_mode=self._audit_policy is HTTPAuditPolicy.GENERIC),
            headers=self._filter_request_headers(merged_headers, force_fingerprint_names=fingerprinted_header_names),
            json=json,
            form=form,
            multipart=multipart_metadata,
            params=_fingerprint_params(
                params,
                request_url=request.original_url,
                honor_development_mode=self._audit_policy is HTTPAuditPolicy.GENERIC,
            ),
            resolved_ip=request.resolved_ip,
        )
        request_data = request_dto.to_dict()

        if self._call_mode_session is not None and self._call_mode_session.mode is RunMode.REPLAY:
            return self._replay_ssrf_request(
                timing=timing,
                method=method_upper,
                request=request,
                logical_request_url=logical_request_url,
                request_dto=request_dto,
                request_headers=merged_headers,
                params=params,
                call_index=call_index,
                follow_redirects=follow_redirects,
                max_redirects=max_redirects,
                allowed_origins=allowed_origins,
                bound_header_origin=bound_header_origin,
                response_classifier=response_classifier,
            )

        if self._semantic_managed_identity_verify:
            session = self._call_mode_session
            if session is None or verify_source_call_id is None:
                raise AuditIntegrityError("Managed identity verify session or source call is missing")
            admitted_source_call_id = session.admit_verify_http_managed_identity(
                request_data=request_data,
                current_state_id=self._state_id,
                current_operation_id=self._operation_id,
                current_call_index=call_index,
                source_call_id=verify_source_call_id,
            )
            if admitted_source_call_id != verify_source_call_id:
                raise AuditIntegrityError("Managed identity verify admitted a different source call")
        else:
            self._admit_verify_call(call_type=CallType.HTTP, request_data=request_data, call_index=call_index)

        response: httpx.Response | None = None
        replay_hops: list[HTTPRedirectReplayHop] = []
        policy_failure: HTTPFailureCode | None = None
        policy_reason: HTTPBodyReason | None = None
        policy_response: HTTPCallResponse | None = None
        policy_limiter_refusal: LimiterWaitExceeded | None = None
        dispatch = _HTTPDispatch()

        try:
            self._acquire_rate_limit(timing=timing)
            # Ephemeral client for SSRF-safe requests: connection_url uses the
            # resolved IP (e.g. https://1.2.3.4:443/path), so all hostnames sharing
            # an IP would map to the same pool key. A shared client would reuse a
            # TLS connection established for hostname-A when requesting hostname-B,
            # silently skipping SNI negotiation and certificate verification.
            # All hops share the same budget, paused during local permit waits.
            with http_deadline_scope(effective_timeout) as deadline:
                with deadline_bound_client(
                    timeout=effective_timeout,
                    trust_env=self._audit_policy is HTTPAuditPolicy.GENERIC,
                    event_hooks={
                        "response": [partial(_admit_raw_redirect_location, manual_follow=follow_redirects, logical_url=logical_request_url)]
                    },
                ) as ssrf_client:
                    response = self._send_ssrf_safe_request(
                        ssrf_client,
                        method_upper,
                        connection_url,
                        headers=merged_headers,
                        extensions=extensions if extensions else None,
                        json=json,
                        form=form,
                        multipart_body=multipart_body,
                        params=params,
                        deadline=deadline,
                        follow_redirects=follow_redirects,
                        logical_url=logical_request_url,
                        before_send=before_send,
                        begin_dispatch=lambda: dispatch.begin(self, call_index, request_dto, merged_headers),
                        timing=timing,
                        known_sent_values=known_sent_values,
                    )

                # Handle redirects with SSRF validation at each hop
                redirect_count = 0
                final_hostname_url = logical_request_url
                if follow_redirects:
                    response, redirect_count, final_hostname_url = self._follow_redirects_safe(
                        response,
                        max_redirects,
                        effective_timeout,
                        merged_headers,
                        original_url=logical_request_url,
                        deadline=deadline,
                        allowed_ranges=allowed_ranges,
                        allowed_origins=allowed_origins,
                        bound_header_origin=bound_header_origin,
                        fingerprinted_header_names=fingerprinted_header_names,
                        replay_hops=replay_hops,
                        parent_timing=timing,
                        known_sent_values=known_sent_values,
                    )

            response_dto, response_data = self._build_response_payload(
                response,
                final_hostname_url,
                redirect_count=redirect_count,
                logical_url=final_hostname_url,
                redirect_hops=tuple(replay_hops),
            )

        except Exception as e:
            if dispatch.publishing:
                raise
            response_payload: HTTPCallResponse | None = None
            error_response_data: Mapping[str, Any] | None = None
            if isinstance(e, HTTPPolicyError):
                response_payload = e.response_payload
                error_response_data = response_payload.to_dict() if response_payload is not None else None
            elif isinstance(e, HTTPResponseBodyRefused) and (response is None or self._audit_policy is not HTTPAuditPolicy.GENERIC):
                response_payload = e.response_payload
                error_response_data = e.response_data
            elif response is not None and self._audit_policy is HTTPAuditPolicy.GENERIC:
                # Keep the initial redirect and each hop, so that replay can repeat a chain which failed.
                response_payload, error_response_data = self._build_response_payload(
                    response,
                    logical_request_url,
                    logical_url=logical_request_url,
                    redirect_count=len(replay_hops),
                    redirect_hops=tuple(replay_hops),
                )
            elif response is not None:
                retained = response.extensions["elspeth_decoded_body"]
                if not isinstance(retained, HTTPDecodedBodyEvidence):
                    raise contract_errors.FrameworkBugError("Failed HTTP parse has invalid owned capture") from None
                response_payload = HTTPCallResponse(
                    response.status_code,
                    self._audit_headers(response),
                    body_size=len(response.content),
                    decoded_body=retained,
                )
                error_response_data = response_payload.to_dict()

            safe_code = _policy_failure_code(e) if self._audit_policy is HTTPAuditPolicy.POWER_AUTOMATE_V1 else None
            safe_code, error_payload = self._ssrf_error_evidence(e, response, safe_code)
            if isinstance(e, LimiterWaitExceeded) and response is not None:
                error_payload = _redirect_refusal_error(response.status_code)
            elif isinstance(e, (InterruptedError, contract_errors.PermitWaitLoss)) and response is not None:
                error_payload = HTTPCallError(
                    type="InterruptedError", message="Redirect interrupted", status_code=response.status_code, request_sent=True
                )
            if safe_code is not None and response_payload is not None:
                error_payload = replace(error_payload, status_code=response_payload.status_code)
            failed_call = self._record_call(
                pending=dispatch.pending,
                call_index=call_index,
                call_type=CallType.HTTP,
                status=CallStatus.ERROR,
                request_data=request_dto,
                response_data=response_payload,
                error=error_payload,
                latency_ms=timing.latency_ms,
                limiter_wait_ms=timing.limiter_wait_ms,
            )

            self._emit_telemetry_after_audit(
                provider=request.host_header,
                call_status=CallStatus.ERROR,
                latency_ms=timing.latency_ms,
                limiter_wait_ms=timing.limiter_wait_ms,
                request_data=request_data,
                response_data=error_response_data,
                request_payload=request_dto,
                response_payload=response_payload,
                call_type_label="http_ssrf_safe",
            )

            if self._call_mode_session is not None and self._call_mode_session.mode is RunMode.VERIFY:
                self._call_mode_session.verify_call(
                    call_type=CallType.HTTP,
                    request_data=request_data,
                    current_state_id=self._state_id,
                    current_operation_id=self._operation_id,
                    current_call_index=call_index,
                    current_call_id=failed_call.call_id,
                    live_status=CallStatus.ERROR,
                    live_response_data=error_response_data,
                    live_error_data=error_payload.to_dict(),
                )

            if safe_code is None or isinstance(
                e, (*contract_errors.TIER_1_ERRORS, InterruptedError, TypeError, AttributeError, KeyError, NameError, AssertionError)
            ):
                raise
            policy_failure = safe_code
            policy_reason = e.reason if isinstance(e, (HTTPResponseBodyRefused, HTTPPolicyError)) else None
            policy_response = response_payload
            if safe_code == "limiter_wait_exceeded":
                policy_limiter_refusal = error_payload.to_limiter_refusal()

        if policy_failure is not None:
            # Raise after the exception handler so external context is absent,
            # including when callers inspect chains rather than rendering them.
            raise HTTPPolicyError(
                policy_failure, response_payload=policy_response, limiter_refusal=policy_limiter_refusal, reason=policy_reason
            )

        if response is None:
            raise contract_errors.FrameworkBugError("HTTP dispatch completed without a response")

        # Classifiers resolving relative links need the final logical URL.
        # The transport request URL carries the pinned IP.
        response.extensions[LOGICAL_URL_EXTENSION] = final_hostname_url
        call_status, error_data, classifier_failure = _response_verdict(response, response_classifier, policy=self._audit_policy)

        # Settle outside the transport handlers so this response produces one
        # final audit row, even if telemetry or verification later raises.
        call = self._record_and_emit(
            pending=dispatch.pending,
            call_index=call_index,
            full_url=final_hostname_url,
            call_status=call_status,
            latency_ms=timing.latency_ms,
            limiter_wait_ms=timing.limiter_wait_ms,
            request_data=request_data,
            response_data=response_data,
            error_data=error_data,
            request_payload=request_dto,
            response_payload=response_dto,
            classifier_failure=classifier_failure,
            telemetry_provider=request.host_header,
            call_type_label="http_ssrf_safe",
        )
        return response, final_hostname_url, call

    def get_ssrf_safe(
        self,
        request: SSRFSafeRequest,
        *,
        timing: CallTiming | None = None,
        response_classifier: ResponseClassifier,
        headers: dict[str, str] | None = None,
        fingerprinted_header_names: frozenset[str] = frozenset(),
        follow_redirects: bool = False,
        max_redirects: int = 10,
        allowed_ranges: Sequence[IPv4Network | IPv6Network] = (),
        allowed_origins: Sequence[HTTPOrigin] = (),
        verify_source_call_id: str | None = None,
        known_sent_values: KnownSentValues = NO_KNOWN_SENT_VALUES,
    ) -> tuple[httpx.Response, str, Call]:
        """GET with SSRF-safe IP pinning and redirect validation.

        Compatibility wrapper around ``request_ssrf_safe()`` for existing
        callers that only fetch pages.
        """
        return self.request_ssrf_safe(
            "GET",
            request,
            timing=timing,
            response_classifier=response_classifier,
            headers=headers,
            fingerprinted_header_names=fingerprinted_header_names,
            follow_redirects=follow_redirects,
            max_redirects=max_redirects,
            allowed_ranges=allowed_ranges,
            allowed_origins=allowed_origins,
            verify_source_call_id=verify_source_call_id,
            known_sent_values=known_sent_values,
        )

    def _follow_redirects_safe(
        self,
        response: httpx.Response,
        max_redirects: int,
        timeout: float,
        original_headers: dict[str, str],
        original_url: str,
        *,
        deadline: HTTPDeadline | None = None,
        allowed_ranges: Sequence[IPv4Network | IPv6Network] = (),
        allowed_origins: Sequence[HTTPOrigin] = (),
        fingerprinted_header_names: frozenset[str] = frozenset(),
        bound_header_origin: HTTPOrigin | None = None,
        replay_hops: list[HTTPRedirectReplayHop] | None = None,
        parent_timing: CallTiming | None = None,
        known_sent_values: KnownSentValues,
    ) -> tuple[httpx.Response, int, str]:
        """Follow HTTP redirects with SSRF validation at each hop.

        Each redirect target is independently resolved and validated against
        the SSRF blocklist, preventing redirect-based SSRF attacks like:
        attacker.com -> 301 -> http://169.254.169.254/

        Args:
            response: Initial response (may be a redirect)
            max_redirects: Maximum number of redirect hops
            timeout: Per-phase timeout ceiling for each hop; the caller's
                ``http_deadline_scope`` bounds all hops together
            original_headers: Headers from original request (minus Host, which is set per-hop)
            original_url: Hostname-based URL for resolving relative redirects.
                response.url is IP-based (from connection_url rewrite), so relative
                Location headers must resolve against the original hostname URL to
                preserve correct Host headers and TLS SNI.
            allowed_ranges: IP networks that may bypass the default SSRF
                blocklist when validating each redirect target. These ranges do
                not bypass the unconditional blocks enforced by
                validate_url_for_ssrf().

        Returns:
            Tuple of (final non-redirect response, number of redirects followed,
            final hostname URL as string). The hostname URL is the logical URL
            after all redirects — distinct from response.url which is IP-based
            due to SSRF pinning.

        Raises:
            SSRFBlockedError: If any redirect target resolves to a blocked IP
            httpx.TooManyRedirects: If redirect chain exceeds max_redirects
        """
        redirects_followed = 0
        # Track the logical hostname URL for resolving relative redirects.
        # response.url is IP-based (from connection_url), so relative Location
        # headers would resolve against the IP instead of the hostname.
        hostname_url = httpx.URL(original_url)

        while response.is_redirect and redirects_followed < max_redirects:
            # Tier 3 external boundary: the redirect Location header is authored
            # by the remote server and may be absent on a malformed redirect.
            # Absence is recorded as None and stops redirect following — never
            # fabricated into a target URL.
            location = response.headers["location"] if "location" in response.headers else None
            if not location:
                break

            # Capture the URL we're redirecting FROM (before updating hostname_url)
            redirect_from = str(hostname_url)

            # Resolve relative URLs against the hostname URL, NOT response.url
            redirect_url = str(hostname_url.join(location))
            refusal = row_url_fingerprint_refusal(redirect_url)
            if refusal is not None:
                raise HTTPRedirectFingerprintRefused(refusal)

            hop_call_index = self._next_call_index()
            hop_number = redirects_followed + 1
            hop_timing = CallTiming()

            # Before admission, a blocked hop's evidence must not claim that
            # origin-bound values were sent. Restore them only after the
            # redirect has passed the exact-origin check below.
            hop_headers = {
                k: v for k, v in original_headers.items() if k.lower() != "host" and k.casefold() not in fingerprinted_header_names
            }
            redirect_url_obj = httpx.URL(redirect_url)
            redirect_host = redirect_url_obj.host or "unknown"
            default_port = 443 if redirect_url_obj.scheme == "https" else 80
            redirect_port = redirect_url_obj.port or default_port
            hop_headers["Host"] = f"{redirect_host}:{redirect_port}" if redirect_port != default_port else redirect_host

            blocked_hop_request_dto = HTTPCallRequest(
                method="GET",
                url=_fingerprint_url(redirect_url),
                headers=self._filter_request_headers(hop_headers, force_fingerprint_names=fingerprinted_header_names),
                hop_number=hop_number,
                redirect_from=_fingerprint_url(redirect_from),
            )

            # CRITICAL: Validate the redirect target for SSRF
            try:
                validate_allowed_http_origin(redirect_url, allowed_origins)
                if bound_header_origin is not None:
                    validate_allowed_http_origin(redirect_url, (bound_header_origin,))
                validation_budget = deadline.remaining() if deadline is not None else timeout
                redirect_request = validate_url_for_ssrf(redirect_url, allowed_ranges=allowed_ranges, timeout=validation_budget)
                if deadline is not None:
                    deadline.remaining()
            except contract_errors.TIER_1_ERRORS:
                raise
            except Exception as redirect_err:
                if self._audit_policy is HTTPAuditPolicy.GENERIC and (
                    isinstance(redirect_err, HTTPDeadlineExceeded)
                    or (isinstance(redirect_err, NetworkError) and redirect_err.kind == "dns_timeout")
                ):
                    redirect_err = httpx.ConnectTimeout("HTTP redirect validation exceeded the remaining deadline")
                self._admit_verify_call(
                    call_type=CallType.HTTP_REDIRECT,
                    request_data=blocked_hop_request_dto.to_dict(),
                    call_index=hop_call_index,
                )
                error_data = _http_error_evidence(redirect_err)
                if replay_hops is not None and _ends_redirects_in_replay(redirect_err):
                    replay_hops.append(HTTPRedirectReplayHop(request=blocked_hop_request_dto, error=error_data))
                blocked_call = self._record_call(
                    call_index=hop_call_index,
                    call_type=CallType.HTTP_REDIRECT,
                    status=CallStatus.ERROR,
                    request_data=blocked_hop_request_dto,
                    error=error_data,
                    latency_ms=hop_timing.latency_ms,
                    limiter_wait_ms=hop_timing.limiter_wait_ms,
                )
                self._verify_redirect_call(
                    call=blocked_call,
                    call_index=hop_call_index,
                    request_data=blocked_hop_request_dto,
                    status=CallStatus.ERROR,
                    error_data=error_data,
                )
                raise redirect_err

            # Update hostname_url to the redirect target for the next iteration.
            # If this was an absolute redirect to a different host, hostname_url
            # now tracks that new host.
            hostname_url = httpx.URL(redirect_url)

            # Build headers for this hop (Host header for virtual hosting)
            hop_headers.update({k: v for k, v in original_headers.items() if k.casefold() in fingerprinted_header_names})
            hop_headers["Host"] = redirect_request.host_header

            # TLS SNI for this hop
            extensions: dict[str, str] = {}
            if redirect_request.scheme == "https":
                extensions["sni_hostname"] = redirect_request.sni_hostname

            # Pre-allocate call index and request data BEFORE the hop so that
            # both success and failure paths can record the hop in the audit trail.
            hop_request_dto = HTTPCallRequest(
                method="GET",
                url=_fingerprint_url(redirect_url),
                headers=self._filter_request_headers(hop_headers, force_fingerprint_names=fingerprinted_header_names),
                resolved_ip=redirect_request.resolved_ip,
                hop_number=hop_number,
                redirect_from=_fingerprint_url(redirect_from),
            )
            self._admit_verify_call(call_type=CallType.HTTP_REDIRECT, request_data=hop_request_dto.to_dict(), call_index=hop_call_index)
            redirects_followed += 1
            dispatch = _HTTPDispatch()

            # Ephemeral client per redirect hop: same TLS/SNI isolation rationale
            # as the initial SSRF-safe request — IP-based connection_url would
            # cause the pool to reuse connections across different hostnames.
            try:
                try:
                    if deadline is not None:
                        deadline.remaining()
                    self._acquire_rate_limit(timing=hop_timing)
                    if deadline is not None:
                        deadline.remaining()
                except HTTPDeadlineExceeded as exc:
                    if self._audit_policy is HTTPAuditPolicy.GENERIC:
                        raise httpx.ConnectTimeout("HTTP redirect exceeded its remaining deadline") from exc
                    raise
                with (
                    _refuse_invalid_redirect(),
                    deadline_bound_client(
                        timeout=timeout,
                        event_hooks={"response": [partial(_admit_raw_redirect_location, manual_follow=True, logical_url=redirect_url)]},
                    ) as hop_client,
                ):
                    with deadline.publishing_request() if deadline is not None else nullcontext():
                        dispatch.begin(self, hop_call_index, hop_request_dto, hop_headers)
                    with hop_timing.provider_call(parent=parent_timing):
                        response = self._request_with_optional_body_cap(
                            hop_client,
                            "GET",
                            redirect_request.connection_url,
                            headers=hop_headers,
                            extensions=extensions if extensions else None,
                            deadline=deadline,
                            known_sent_values=known_sent_values,
                        )
            except InvalidHTTPHeaderValue:
                self._record_header_refusal(hop_call_index, hop_request_dto, hop_timing, redirect=True, pending=dispatch.pending)
                raise
            except Exception as hop_err:
                if dispatch.publishing:
                    raise
                hop_response_payload = hop_err.response_payload if isinstance(hop_err, HTTPResponseBodyRefused) else None
                # Record the failed hop in the audit trail so lineage is complete
                error_data = _http_error_evidence(hop_err)
                if replay_hops is not None and _ends_redirects_in_replay(hop_err):
                    replay_hops.append(HTTPRedirectReplayHop(request=hop_request_dto, error=error_data))
                failed_hop_call = self._record_call(
                    pending=dispatch.pending,
                    call_index=hop_call_index,
                    call_type=CallType.HTTP_REDIRECT,
                    status=CallStatus.ERROR,
                    request_data=hop_request_dto,
                    response_data=hop_response_payload,
                    error=error_data,
                    latency_ms=hop_timing.latency_ms,
                    limiter_wait_ms=hop_timing.limiter_wait_ms,
                )
                self._verify_redirect_call(
                    call=failed_hop_call,
                    call_index=hop_call_index,
                    request_data=hop_request_dto,
                    status=CallStatus.ERROR,
                    response_data=hop_response_payload,
                    error_data=error_data,
                )
                raise

            # Record this redirect hop in the audit trail.
            # Each hop is a real network call — it may hit a different server.
            hop_response_dto = HTTPCallResponse(
                status_code=response.status_code,
                headers=self._audit_headers(response),
                transport=self._build_replay_transport(response),
            )
            if replay_hops is not None:
                replay_hops.append(HTTPRedirectReplayHop(request=hop_request_dto, response=hop_response_dto))

            hop_status, hop_error = _redirect_hop_verdict(response.status_code, self._audit_policy)
            hop_call = self._record_call(
                pending=dispatch.pending,
                call_index=hop_call_index,
                call_type=CallType.HTTP_REDIRECT,
                status=hop_status,
                request_data=hop_request_dto,
                response_data=hop_response_dto,
                error=hop_error,
                latency_ms=hop_timing.latency_ms,
                limiter_wait_ms=hop_timing.limiter_wait_ms,
            )
            self._verify_redirect_call(
                call=hop_call,
                call_index=hop_call_index,
                request_data=hop_request_dto,
                status=hop_status,
                response_data=hop_response_dto,
                error_data=hop_error,
            )

        if response.is_redirect and redirects_followed >= max_redirects:
            raise httpx.TooManyRedirects(
                f"Exceeded {max_redirects} redirects",
                request=response.request,
            )

        return response, redirects_followed, str(hostname_url)
