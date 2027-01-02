"""Dataverse OData v4 REST API client.

Pure protocol client for Microsoft Dataverse. Handles authentication,
pagination (OData nextLink and FetchXML paging cookie), rate limiting,
error classification, and SSRF validation. Does NOT record audit calls —
the source/sink plugin is responsible for calling ctx.record_call() after
each HTTP call.
"""

from __future__ import annotations

import email.utils
import fnmatch
import math
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

import httpx
import structlog
from pydantic import BaseModel, Field, model_validator

from elspeth.contracts.audited_url import fingerprint_url
from elspeth.contracts.call_data import HTTPCallError
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.contracts.freeze import freeze_fields
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue, reject_http_header, require_bearer_token
from elspeth.contracts.json_parser import parse_json_strict
from elspeth.contracts.known_sent_values import KnownSentValues
from elspeth.contracts.malformed_response import MalformedResponseError, ResponseRefusedError
from elspeth.contracts.sink_effect_timing import record_member_call_timing
from elspeth.core.security.web import NetworkError, SSRFBlockedError, SSRFSafeRequest, validate_url_for_ssrf
from elspeth.core.url_validation import validate_credential_safe_https_url
from elspeth.plugins.infrastructure.clients.base import CallTiming, acquire_rate_limit
from elspeth.plugins.infrastructure.clients.deadline import deadline_bound_client, http_deadline_scope
from elspeth.plugins.infrastructure.clients.fingerprinting import filter_response_headers, fingerprint_headers, safe_http_error_text
from elspeth.plugins.infrastructure.clients.response_text import decode_response_text, has_no_content

if TYPE_CHECKING:
    from typing import Self

    from azure.identity import ClientSecretCredential, DefaultAzureCredential, ManagedIdentityCredential

    from elspeth.contracts.contexts import LimiterProtocol

logger = structlog.get_logger(__name__)


# Microsoft-documented Dataverse environment domain patterns.
# Used for SSRF pre-filtering before IP-pinning validation.
DATAVERSE_DOMAIN_ALLOWLIST = (
    "*.crm.dynamics.com",  # Commercial cloud (default)
    "*.crm2.dynamics.com",  # Regional commercial instances
    "*.crm3.dynamics.com",
    "*.crm4.dynamics.com",
    "*.crm5.dynamics.com",
    "*.crm6.dynamics.com",
    "*.crm7.dynamics.com",
    "*.crm8.dynamics.com",
    "*.crm9.dynamics.com",  # US Government (GCC)
    "*.crm10.dynamics.com",
    "*.crm11.dynamics.com",
    "*.crm.microsoftdynamics.us",  # US Government (GCC High)
    "*.crm.appsplatform.us",  # US Government (DoD)
    "*.crm.microsoftdynamics.de",  # Germany (legacy)
    "*.crm.dynamics.cn",  # China (21Vianet)
)

# Regex for validating additional domain patterns.
# Must target a legitimate Microsoft sovereign cloud TLD with valid hostname labels.
_ADDITIONAL_DOMAIN_PATTERN = re.compile(
    r"(\*\.)?([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+"
    r"(dynamics\.com|dynamics\.cn|microsoftdynamics\.(us|de)|appsplatform\.us)"
)

# Maximum consecutive empty pages before pagination terminates.
_MAX_CONSECUTIVE_EMPTY_PAGES = 3

# Dataverse returns the FetchXML paging annotations only when the request asks
# for them (Microsoft "Page results using FetchXml", Web API tab).
_FETCHXML_PAGING_ANNOTATIONS = (
    "Microsoft.Dynamics.CRM.fetchxmlpagingcookie",
    "Microsoft.Dynamics.CRM.morerecords",
)


def dataverse_request_headers() -> dict[str, str]:
    """Headers known before acquiring a permit or an access token."""
    return {"Accept": "application/json", "OData-MaxVersion": "4.0", "OData-Version": "4.0"}


def _include_annotations_headers(annotations: tuple[str, ...]) -> dict[str, str]:
    """Build the one Prefer header asking Dataverse for these instance annotations.

    Dataverse omits every instance annotation (formatted values, lookup
    metadata, FetchXML paging) unless the request names it in
    ``Prefer: odata.include-annotations``. The names share one comma-separated
    preference so a request never carries two Prefer headers. No annotations,
    no header.
    """
    if not annotations:
        return {}
    return {"Prefer": f'odata.include-annotations="{",".join(annotations)}"'}


class DataverseClientError(Exception):
    """Exception for Dataverse protocol-level errors.

    Raised by DataverseClient for HTTP errors, JSON parse failures, and
    SSRF validation rejections. The source/sink plugin catches these to
    record audit entries via ctx.record_call() before re-raising for
    engine retry/quarantine handling.

    error_category is a typed classification set at the raise site,
    enabling structured audit recording without fragile string-matching.

    retry_after is the delay in seconds a 429/503 response's Retry-After
    header asked for (delta-seconds or HTTP-date form), so a retry path can
    wait at least that long; None when the server named no usable delay.

    throttle_waits are the seconds the client already waited on throttled
    (429/503) responses before giving up with this error; empty when it
    never waited.
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        status_code: int | None = None,
        latency_ms: float | None = None,
        limiter_wait_ms: float | None = None,
        error_category: str = "protocol_error",
        request_url: str | None = None,
        request_headers: dict[str, str] | None = None,
        retry_after: float | None = None,
        throttle_waits: tuple[float, ...] = (),
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        self.latency_ms = latency_ms
        self.limiter_wait_ms = limiter_wait_ms
        self.error_category = error_category
        self.request_url = request_url
        self.request_headers = request_headers
        self.retry_after = retry_after
        self.throttle_waits = throttle_waits


class DataverseThrottleInterrupted(DataverseClientError):
    """Shutdown ended the retry wait after a throttled HTTP response."""


class DataverseLimiterRefusal(DataverseClientError):
    """Carry the unsent request and its wait to the plugin that owns the audit."""

    def __init__(
        self, refusal: LimiterWaitExceeded, *, url: str, extra_headers: dict[str, str] | None, limiter_wait_ms: float | None
    ) -> None:
        super().__init__(
            str(refusal),
            retryable=False,
            error_category="limiter_wait_exceeded",
            limiter_wait_ms=limiter_wait_ms,
            request_url=url,
            request_headers=fingerprint_headers({**dataverse_request_headers(), **(extra_headers or {})}),
        )
        self.refusal = refusal


class DataverseNotConnected(DataverseClientError):
    """No connection was made or handed out, so no part of the request left."""


class DataverseHeaderRefusal(DataverseClientError):
    """A local header check stopped the request before transport."""

    def __init__(self, *, url: str, request_headers: dict[str, str], limiter_wait_ms: float | None) -> None:
        self.refusal = HTTPCallError.invalid_header()
        super().__init__(
            self.refusal.message,
            retryable=False,
            error_category=self.refusal.type,
            limiter_wait_ms=limiter_wait_ms,
            request_url=url,
            request_headers=request_headers,
        )


# Throttling statuses the client waits out in place (service-protection 429
# and server-busy 503). A throttled request was rejected before execution, so
# re-sending it is safe for GET and the idempotent upsert PATCH alike.
_THROTTLE_STATUS_CODES = frozenset({429, 503})
# Wait used when a throttled response names no Retry-After; doubled per wait
# up to retry_after_cap, and never shorter than the server's Retry-After.
_THROTTLE_INITIAL_BACKOFF_SECONDS = 1.0
# Total seconds one request may spend waiting on throttled responses.
DEFAULT_THROTTLE_WAIT_BUDGET_SECONDS = 300.0

# Total wall-clock deadline from dispatch for one Dataverse request (DNS,
# connect, TLS, send, headers, body). The registry owns the limiter wait cap.
DATAVERSE_REQUEST_TIMEOUT_SECONDS = 30.0


def _parse_retry_after(value: str | None) -> float | None:
    """Parse an RFC 9110 Retry-After value (delta-seconds or HTTP-date) to seconds.

    Tier 3: a response header. Returns None for an absent or unusable value;
    an HTTP-date in the past means "now" (0.0).
    """
    if value is None:
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            # RFC 9110 HTTP-dates are GMT; parsedate_to_datetime returns a
            # naive datetime for the obsolete "-0000" zone.
            when = when.replace(tzinfo=UTC)
        return max(0.0, (when - datetime.now(UTC)).total_seconds())
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


@dataclass(frozen=True, slots=True)
class DataversePageResponse:
    """Validated page response from Dataverse.

    Constructed by DataverseClient after Tier 3 validation (JSON parse,
    NaN/Infinity rejection, structure validation). The source/sink plugin
    consumes this as Tier 2 data.
    """

    status_code: int
    rows: list[dict[str, Any]]
    latency_ms: float
    headers: dict[str, str]
    request_headers: dict[str, str]  # Headers actually sent in the request (already fingerprinted)
    request_url: str  # URL that was actually fetched (for accurate audit trail)
    next_link: str | None  # @odata.nextLink URL, if present (structured queries)
    paging_cookie: str | None  # FetchXML paging cookie, if present
    more_records: bool | None  # True/False if Dataverse stated it; None if field absent
    # Seconds waited on throttled (429/503) responses before this response.
    throttle_waits: tuple[float, ...] = ()
    limiter_wait_ms: float | None = None
    # A non-Unicode cookie on an explicitly final page cannot be reproduced.
    # Keep that distinct from a response that never included a cookie.
    omitted_terminal_cookie: bool = False

    def __post_init__(self) -> None:
        if self.omitted_terminal_cookie and (
            self.more_records is not False or self.paging_cookie is not None or self.next_link is not None
        ):
            raise ValueError("Only a final page without a continuation may omit a received cookie")
        if self.next_link is not None and self.paging_cookie is not None:
            raise ValueError(
                "next_link and paging_cookie are mutually exclusive — OData queries use next_link, FetchXML queries use paging_cookie"
            )
        # A decoded JSON array can be deeper than the immutable page can
        # represent. Preserve the physical request for the error recorder.
        try:
            freeze_fields(self, "rows", "headers", "request_headers")
        except RecursionError:
            raise self._protocol_error("Dataverse page nesting is too deep. Reduce nested fields in the query.") from None

    @property
    def announces_more(self) -> bool:
        cookie_counts = self.more_records is None and self.paging_cookie is not None
        return self.next_link is not None or self.more_records is True or cookie_counts

    def _protocol_error(self, message: str) -> DataverseClientError:
        return DataverseClientError(
            message,
            retryable=False,
            error_category="protocol_violation",
            status_code=self.status_code,
            latency_ms=self.latency_ms,
            limiter_wait_ms=self.limiter_wait_ms,
            request_url=self.request_url,
            request_headers=self.request_headers,
        )

    def for_source_read(self, *, require_odata_link: bool = False) -> Self:
        """Admit pagination metadata before the source records or advances this page."""
        if require_odata_link and self.next_link is None and self.announces_more:
            raise self._protocol_error("Dataverse indicated more records for a structured query without providing @odata.nextLink.")
        try:
            if self.next_link is not None:
                self.next_link.encode("utf-8")
                urllib.parse.urlsplit(self.next_link)
            elif self.paging_cookie is not None:
                self.paging_cookie.encode("utf-8")
        except ValueError:
            # A JSON escape may decode to a lone surrogate. Only an explicitly
            # final page can proceed without the cookie received on the wire.
            if self.paging_cookie is not None and self.more_records is False:
                return replace(self, paging_cookie=None, omitted_terminal_cookie=True)
            raise self._protocol_error("Dataverse returned invalid pagination metadata") from None
        return self


def _fetchxml_page_one_may_be_truncated(root: ET.Element, row_count: int) -> bool:
    """Whether an unannotated FetchXML page 1 could be a truncated result set.

    ``top`` is documented as incompatible with paging, so a ``top`` query is a
    complete result. An empty page or one shorter than ``count`` is the end.
    A page that fills ``count``, or any non-empty page when ``count`` is unset
    (the server default page size applies), may have more rows behind it.
    """
    if "top" in root.attrib or row_count == 0:
        return False
    count = root.get("count")
    if count is None:
        return True
    try:
        return row_count >= int(count)
    except ValueError:
        # Unreadable count: the page size is unknown, so assume it may be full.
        return True


def _extract_fetchxml_paging_cookie(page: DataversePageResponse, annotation: str) -> str:
    """Parse the Tier 3 fetchxmlpagingcookie annotation into the cookie to send back.

    Dataverse returns a wrapper element such as
    ``<cookie pagenumber="2" pagingcookie="%253ccookie..." istracking="False" />``
    (Microsoft "Page results using FetchXml", Web API tab). The paging cookie
    is the wrapper's ``pagingcookie`` attribute, URL-encoded twice.
    """

    def _violation(detail: str) -> DataverseClientError:
        return DataverseClientError(
            f"FetchXML pagination: malformed '@Microsoft.Dynamics.CRM.fetchxmlpagingcookie' annotation — {detail}",
            retryable=False,
            error_category="protocol_violation",
            status_code=page.status_code,
            latency_ms=page.latency_ms,
            limiter_wait_ms=page.limiter_wait_ms,
            request_url=page.request_url,
            request_headers=page.request_headers,
        )

    try:
        wrapper = ET.fromstring(annotation)
    except ET.ParseError as exc:
        raise _violation(f"not a parseable XML element ({exc})") from exc

    encoded_cookie = wrapper.get("pagingcookie")
    if encoded_cookie is None:
        raise _violation(f"<{wrapper.tag}> element has no 'pagingcookie' attribute")
    return urllib.parse.unquote(urllib.parse.unquote(encoded_cookie))


def _https_origin(url: str) -> tuple[str, int] | None:
    """The (lower-cased host, port) of an https URL, or None for any other URL.

    An unreadable port (``ValueError`` from urllib) also yields None, so the
    caller rejects it rather than guessing an origin.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https" or parsed.hostname is None:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return parsed.hostname.lower(), 443 if port is None else port


class DataverseAuthConfig(BaseModel):
    """Authentication configuration for Dataverse connections."""

    # Validation errors never echo the authored input: it carries client_secret.
    model_config = {"extra": "forbid", "frozen": True, "hide_input_in_errors": True}

    method: Literal["service_principal", "managed_identity"]

    # Service principal fields (required when method=service_principal)
    # repr=False on client_secret prevents credential exposure in stack traces
    tenant_id: str | None = None
    client_id: str | None = None
    client_secret: str | None = Field(default=None, repr=False, json_schema_extra={"elspeth_secret_config": True})

    @model_validator(mode="after")
    def validate_auth_fields(self) -> Self:
        if self.method == "service_principal":
            missing = []
            if not self.tenant_id or not self.tenant_id.strip():
                missing.append("tenant_id")
            if not self.client_id or not self.client_id.strip():
                missing.append("client_id")
            if not self.client_secret or not self.client_secret.strip():
                missing.append("client_secret")
            if missing:
                raise ValueError(f"service_principal auth requires: {', '.join(missing)}")
        return self

    def create_credential(self) -> ClientSecretCredential | ManagedIdentityCredential:
        """Construct an azure-identity credential from this config.

        Returns the appropriate credential type based on the configured
        auth method. Fields are guaranteed non-None by model_validator
        for service_principal mode.

        Returns:
            ClientSecretCredential or ManagedIdentityCredential

        Raises:
            ImportError: If azure-identity is not installed.
        """
        from azure.identity import ClientSecretCredential, ManagedIdentityCredential

        if self.method == "service_principal":
            if self.tenant_id is None or self.client_id is None or self.client_secret is None:
                missing = [
                    field_name
                    for field_name, value in (
                        ("tenant_id", self.tenant_id),
                        ("client_id", self.client_id),
                        ("client_secret", self.client_secret),
                    )
                    if value is None
                ]
                raise RuntimeError(
                    f"service_principal auth fields are None at credential creation time: {missing}. "
                    f"model_validator should have rejected this at construction — this is a bug."
                )
            return ClientSecretCredential(
                tenant_id=self.tenant_id,
                client_id=self.client_id,
                client_secret=self.client_secret,
            )
        return ManagedIdentityCredential()


def _validate_domain_allowlist(hostname: str, additional_domains: tuple[str, ...] = ()) -> bool:
    """Validate hostname against Dataverse domain allowlist.

    Uses fnmatch on the hostname component only (not full URL).
    fnmatch applies implicit anchoring — pattern must match the entire
    hostname string, preventing suffix injection attacks.

    Args:
        hostname: Hostname to validate
        additional_domains: Extra domain patterns (append-only)

    Returns:
        True if hostname matches any allowed pattern
    """
    all_patterns = DATAVERSE_DOMAIN_ALLOWLIST + additional_domains
    return any(fnmatch.fnmatch(hostname, pattern) for pattern in all_patterns)


def validate_additional_domain(pattern: str) -> None:
    """Validate an additional domain pattern for safety.

    Rejects patterns that don't target a legitimate Microsoft sovereign
    cloud TLD.

    Args:
        pattern: Domain pattern to validate

    Raises:
        ValueError: If pattern doesn't match the safety guard regex
    """
    if not _ADDITIONAL_DOMAIN_PATTERN.fullmatch(pattern):
        raise ValueError(
            f"Additional domain pattern {pattern!r} rejected: must target a Microsoft "
            f"sovereign cloud TLD (dynamics.com, dynamics.cn, microsoftdynamics.us, "
            f"microsoftdynamics.de, appsplatform.us) with valid hostname labels."
        )


class DataverseClient:
    """OData v4 REST API client for Microsoft Dataverse.

    Handles protocol-level concerns:
    - Authentication via azure-identity (service principal or managed identity)
    - Pagination (OData nextLink and FetchXML paging cookie)
    - Rate limiting via shared RateLimitRegistry
    - Error classification (retryable vs non-retryable)
    - SSRF validation on all URLs (domain allowlist + IP-pinning)
    - Strict JSON parsing (NaN/Infinity rejection at Tier 3 boundary)

    Does NOT record audit calls — returns response data to the caller.
    The source/sink plugin calls ctx.record_call() after each HTTP call.
    """

    def __init__(
        self,
        *,
        environment_url: str,
        credential: ClientSecretCredential | DefaultAzureCredential | ManagedIdentityCredential,
        api_version: str = "v9.2",
        limiter: LimiterProtocol | None = None,
        retry_after_cap: float = 60.0,
        additional_domains: tuple[str, ...] = (),
        before_request: Callable[[str, Mapping[str, str]], None] | None = None,
        throttle_wait_budget_seconds: float = DEFAULT_THROTTLE_WAIT_BUDGET_SECONDS,
        shutdown_event: threading.Event | None = None,
        on_throttle: Callable[[DataverseClientError, float], None] | None = None,
        request_timeout_seconds: float = DATAVERSE_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        if not math.isfinite(request_timeout_seconds) or request_timeout_seconds <= 0:
            raise ValueError("request_timeout_seconds must be a finite, positive number of seconds")
        raw_environment_url = environment_url.rstrip("/")
        parsed = urllib.parse.urlparse(raw_environment_url)
        hostname = parsed.hostname
        if hostname is None:
            raise DataverseClientError(
                f"Cannot extract hostname from environment_url: {environment_url!r}",
                retryable=False,
            )

        try:
            safe_environment_url = validate_credential_safe_https_url(raw_environment_url, field_name="environment_url")
        except ValueError as exc:
            raise DataverseClientError(str(exc), retryable=False) from exc

        self._environment_url = safe_environment_url.rstrip("/")
        self._environment_origin = _https_origin(self._environment_url)
        self._credential = credential
        self._api_version = api_version
        self._limiter = limiter
        self._retry_after_cap = retry_after_cap
        self._additional_domains = additional_domains
        self._before_request = before_request
        self._throttle_wait_budget = throttle_wait_budget_seconds
        self._shutdown_event = shutdown_event
        self._on_throttle = on_throttle

        # Validate environment_url against domain allowlist
        if not _validate_domain_allowlist(hostname, self._additional_domains):
            raise DataverseClientError(
                f"environment_url hostname {hostname!r} does not match any Dataverse "
                f"domain pattern. Allowed patterns: {DATAVERSE_DOMAIN_ALLOWLIST}",
                retryable=False,
            )

        # Token scope for Dataverse
        self._token_scope = f"{self._environment_url}/.default"

        # Pooled, deadline-bound httpx client. Redirects are never followed:
        # they would bypass the two-layer SSRF validation. Every request runs
        # inside http_deadline_scope, so the timeout is its total wall time.
        self._request_timeout_seconds = request_timeout_seconds
        self._client = deadline_bound_client(timeout=request_timeout_seconds)

        # Instance-level flag: credential reconstruction is allowed at most
        # once per client lifetime. A second 401 after reconstruction means the
        # credentials themselves are invalid, not just an expired token.
        # Intentionally NOT reset per-pagination — prevents infinite auth loops
        # across long multi-page fetches.
        self._auth_retried = False

    def _auth_headers(self) -> tuple[dict[str, str], KnownSentValues]:
        """Build the Authorization header and retain the exact token."""
        token = self._credential.get_token(self._token_scope).token
        if type(token) is not str or not token:
            reject_http_header("Authorization")
        require_bearer_token(token)
        return {"Authorization": f"Bearer {token}", **dataverse_request_headers()}, KnownSentValues((token,))

    def get_auth_headers(self) -> dict[str, str]:
        """Get current authorization headers for caller-owned audit fingerprinting."""
        return self._auth_headers()[0]

    def _validate_url_ssrf(self, url: str) -> SSRFSafeRequest:
        """Two-layer SSRF validation: domain allowlist + IP-pinning.

        Returns an SSRFSafeRequest with the resolved IP pinned. Callers
        MUST use safe_request.connection_url for the actual HTTP call
        and pass safe_request.host_header as the Host header. This
        prevents DNS rebinding between validation and connection.

        Args:
            url: URL to validate

        Returns:
            SSRFSafeRequest with pinned IP for direct connection

        Raises:
            DataverseClientError: If URL fails either validation layer
        """
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname

        if hostname is None:
            # The message persists via error_data["message"], so the embedded
            # URL is fingerprinted; request_url keeps the raw value for callers.
            raise DataverseClientError(
                f"Cannot extract hostname from URL: {fingerprint_url(url)!r}",
                retryable=False,
                request_url=url,
            )

        # Layer 1: Domain allowlist pre-filter
        if not _validate_domain_allowlist(hostname, self._additional_domains):
            raise DataverseClientError(
                f"URL hostname {hostname!r} rejected by domain allowlist. Possible SSRF attempt via @odata.nextLink redirection.",
                retryable=False,
                error_category="ssrf_rejected",
                request_url=url,
            )

        # Layer 2: IP-pinning validation (prevents DNS rebinding)
        try:
            return validate_url_for_ssrf(url)
        except (SSRFBlockedError, NetworkError) as exc:
            raise DataverseClientError(
                f"URL {fingerprint_url(url)!r} failed IP-pinning SSRF validation: {exc}",
                retryable=False,
                error_category="ssrf_rejected",
                request_url=url,
            ) from exc

    def _classify_error(
        self,
        status_code: int,
        headers: dict[str, str],
        latency_ms: float,
        *,
        limiter_wait_ms: float | None = None,
        request_url: str | None = None,
        request_headers: dict[str, str] | None = None,
    ) -> DataverseClientError:
        """Classify HTTP error by status code.

        Returns a DataverseClientError with retryable flag set appropriately.
        """
        # 429: Rate limited — check Retry-After
        if status_code == 429:
            parsed_retry_after = _parse_retry_after(headers["retry-after"] if "retry-after" in headers else None)
            retry_after = 1.0 if parsed_retry_after is None else parsed_retry_after

            # Clamp for classification: floor=1, ceiling=retry_after_cap
            effective = max(1.0, min(retry_after, self._retry_after_cap))

            # If server requests longer than cap, classify as non-retryable
            if retry_after > self._retry_after_cap:
                return DataverseClientError(
                    f"Rate limited with Retry-After {retry_after}s exceeding cap "
                    f"of {self._retry_after_cap}s — classifying as non-retryable "
                    f"(server signaling extended unavailability)",
                    retryable=False,
                    status_code=status_code,
                    latency_ms=latency_ms,
                    limiter_wait_ms=limiter_wait_ms,
                    request_url=request_url,
                    request_headers=request_headers,
                    retry_after=parsed_retry_after,
                )
            return DataverseClientError(
                f"Rate limited (429) with Retry-After {effective}s",
                retryable=True,
                status_code=status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=request_url,
                request_headers=request_headers,
                retry_after=parsed_retry_after,
            )

        # 401: Auth failure — retryable once via credential reconstruction
        if status_code == 401:
            return DataverseClientError(
                "Authentication failed (401) — token may be expired",
                retryable=not self._auth_retried,
                status_code=status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                error_category="auth_failure",
                request_url=request_url,
                request_headers=request_headers,
            )

        # Non-retryable client errors
        if status_code in (400, 403, 404, 409, 412):
            labels = {
                400: "Bad request",
                403: "Forbidden",
                404: "Not found",
                409: "Conflict (duplicate)",
                412: "Precondition failed (optimistic concurrency)",
            }
            return DataverseClientError(
                f"{labels[status_code]} ({status_code})",
                retryable=False,
                status_code=status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=request_url,
                request_headers=request_headers,
            )

        # 5xx: Retryable server errors. A 503 is Dataverse's server-busy
        # throttle and may name a Retry-After, carried like the 429's.
        if 500 <= status_code < 600:
            return DataverseClientError(
                f"Server error ({status_code})",
                retryable=True,
                status_code=status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=request_url,
                request_headers=request_headers,
                retry_after=(
                    _parse_retry_after(headers["retry-after"] if "retry-after" in headers else None) if status_code == 503 else None
                ),
            )

        # Any other error status
        return DataverseClientError(
            f"Unexpected HTTP status {status_code}",
            retryable=False,
            status_code=status_code,
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            request_url=request_url,
            request_headers=request_headers,
        )

    def _send_with_throttle_retry(self, send: Callable[[], DataversePageResponse]) -> DataversePageResponse:
        """Run one request via ``send``, waiting out throttled (429/503) responses.

        A retryable 429/503 is re-sent after waiting at least the server's
        Retry-After (and at least an exponential backoff starting at 1s,
        capped at retry_after_cap, so Retry-After: 0 cannot spin). The waits
        of one request share throttle_wait_budget_seconds: a wait that does
        not fit the remaining budget is never slept — the throttled error is
        raised (still retryable) instead. A set shutdown_event ends a wait
        early the same way. on_throttle sees each waited-out throttled error
        and its wait once the wait completes and before the re-send, so the
        caller records that call (a throttled error that ends retrying is
        instead raised, for the caller's error path to record once); the waits are also carried on the returned page
        and on the final error as throttle_waits. Other errors are raised
        unchanged on their first occurrence.
        """
        waits: list[float] = []
        backoff = _THROTTLE_INITIAL_BACKOFF_SECONDS
        while True:
            try:
                page = send()
            except DataverseClientError as exc:
                if not exc.retryable or exc.status_code not in _THROTTLE_STATUS_CODES:
                    if waits:
                        # The final attempt can be refused locally after earlier
                        # requests received and honored a provider Retry-After.
                        exc.throttle_waits = tuple(waits)
                    raise
                wait = backoff if exc.retry_after is None else max(backoff, exc.retry_after)
                spent = sum(waits)
                if wait > self._throttle_wait_budget - spent:
                    if not waits:
                        raise
                    raise self._throttle_stop(
                        exc,
                        waits,
                        f"throttle wait budget of {self._throttle_wait_budget}s exhausted "
                        f"(waited {spent}s over {len(waits)} wait(s); next wait {wait}s)",
                    ) from exc
                if self._shutdown_event is None:
                    time.sleep(wait)
                elif self._shutdown_event.wait(timeout=wait):
                    raise self._throttle_stop(
                        exc, waits, "shutdown requested during throttle wait", error_type=DataverseThrottleInterrupted
                    ) from exc
                waits.append(wait)
                if self._on_throttle is not None:
                    self._on_throttle(exc, wait)
                backoff = min(backoff * 2.0, self._retry_after_cap)
                continue
            if waits:
                return replace(page, throttle_waits=tuple(waits))
            return page

    @staticmethod
    def _throttle_stop(
        exc: DataverseClientError, waits: list[float], why: str, *, error_type: type[DataverseClientError] = DataverseClientError
    ) -> DataverseClientError:
        """The still-retryable error that ends throttle retrying without another send."""
        return error_type(
            f"{exc} — {why}",
            retryable=True,
            status_code=exc.status_code,
            latency_ms=exc.latency_ms,
            limiter_wait_ms=exc.limiter_wait_ms,
            error_category=exc.error_category,
            request_url=exc.request_url,
            request_headers=exc.request_headers,
            retry_after=exc.retry_after,
            throttle_waits=tuple(waits),
        )

    def _prepare_request(
        self,
        url: str,
        *,
        timing: CallTiming,
        extra_headers: dict[str, str] | None,
        before_send: Callable[[], None] | None,
    ) -> tuple[str, dict[str, str], dict[str, bytes] | None, dict[str, str], KnownSentValues]:
        """Do everything that comes before the send. A failure here proves that nothing of this request left.

        Returns the pinned URL, headers, transport extensions, fingerprints and exact token.
        """
        try:
            acquire_rate_limit(self._limiter, self._shutdown_event, timing=timing)
        except LimiterWaitExceeded as exc:
            raise DataverseLimiterRefusal(exc, url=url, extra_headers=extra_headers, limiter_wait_ms=timing.limiter_wait_ms) from exc

        limiter_wait_ms = timing.limiter_wait_ms
        try:
            auth_headers, known_sent_values = self._auth_headers()
        except InvalidHTTPHeaderValue:
            raise DataverseHeaderRefusal(
                url=url,
                request_headers=fingerprint_headers({**dataverse_request_headers(), **(extra_headers or {})}),
                limiter_wait_ms=limiter_wait_ms,
            ) from None
        headers = {**auth_headers, **(extra_headers or {})}
        # Fingerprint every header that will be sent (sensitive values become
        # fingerprints, the rest pass through) early so every error path can
        # carry the request metadata for an accurate audit trail.
        fingerprinted = fingerprint_headers(headers)

        # Pin each admitted request, including continuations and throttle retries.
        try:
            ssrf_safe = self._validate_url_ssrf(url)
        except DataverseClientError as exc:
            exc.limiter_wait_ms = limiter_wait_ms
            if exc.request_headers is None:
                exc.request_headers = fingerprinted
            raise

        # Connect to the pinned IP and set the Host header for virtual hosting.
        # The sni_hostname extension tells httpx/httpcore to use the original
        # domain for TLS SNI and certificate verification instead of the IP literal.
        extensions: dict[str, bytes] | None = None
        connection_url = ssrf_safe.connection_url
        headers["Host"] = ssrf_safe.host_header
        if ssrf_safe.scheme == "https":
            extensions = {"sni_hostname": ssrf_safe.sni_hostname.encode("ascii")}

        # A permit does not confer a sink lease. Recheck the member after
        # admission and request setup, immediately before each physical send.
        if before_send is not None:
            before_send()
        return connection_url, headers, extensions, fingerprinted, known_sent_values

    def _send_request(
        self,
        method: str,
        url: str,
        *,
        connection_url: str,
        headers: dict[str, str],
        extensions: dict[str, bytes] | None,
        fingerprinted: dict[str, str],
        known_sent_values: KnownSentValues,
        timing: CallTiming,
        json_body: dict[str, object] | None,
    ) -> httpx.Response:
        """Measure only the pinned HTTP exchange."""
        limiter_wait_ms = timing.limiter_wait_ms
        try:
            with (
                http_deadline_scope(self._request_timeout_seconds),
                timing.provider_call(),
                self._client.stream(method, connection_url, json=json_body, headers=headers, extensions=extensions) as response,
            ):
                if response.status_code not in _THROTTLE_STATUS_CODES:
                    response.read()
                return response
        except InvalidHTTPHeaderValue:
            raise DataverseHeaderRefusal(url=url, request_headers=fingerprinted, limiter_wait_ms=limiter_wait_ms) from None
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise DataverseNotConnected(
                f"Connection failed: {known_sent_values.replaced_text(safe_http_error_text(str(exc)))}",
                retryable=True,
                latency_ms=timing.latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            ) from exc
        except httpx.TimeoutException as exc:
            raise DataverseClientError(
                f"Request timed out: {known_sent_values.replaced_text(safe_http_error_text(str(exc)))}",
                retryable=True,
                latency_ms=timing.latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            ) from exc
        except httpx.HTTPError as exc:
            raise DataverseClientError(
                f"HTTP error: {known_sent_values.replaced_text(safe_http_error_text(str(exc)))}",
                retryable=True,
                latency_ms=timing.latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            ) from exc

    def _execute_request(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, object] | None = None,
        extra_headers: dict[str, str] | None = None,
        before_send: Callable[[], None] | None = None,
        page_number: int | None = None,
    ) -> DataversePageResponse:
        """Execute and validate one Dataverse GET or PATCH, including a retry after a throttle."""
        if self._before_request is not None:
            # VERIFY compares the intended non-auth headers before acquiring a token.
            self._before_request(url, extra_headers or {})
        timing = CallTiming()
        response = None
        unsent = True
        try:
            connection_url, headers, extensions, fingerprinted, known_sent_values = self._prepare_request(
                url, timing=timing, extra_headers=extra_headers, before_send=before_send
            )
            unsent = False
            response = self._send_request(
                method,
                url,
                connection_url=connection_url,
                headers=headers,
                extensions=extensions,
                fingerprinted=fingerprinted,
                known_sent_values=known_sent_values,
                timing=timing,
                json_body=json_body,
            )
        except DataverseNotConnected:
            unsent = True
            raise
        finally:
            # Each dispatch contributes separately, even if the next acquisition
            # is refused or interrupted before the retry reaches the provider.
            record_member_call_timing(
                latency_ms=None if unsent else timing.latency_ms,
                limiter_wait_ms=timing.limiter_wait_ms,
                status_code=response.status_code if response is not None else None,
                unsent=unsent,
            )
        latency_ms = timing.latency_ms
        assert latency_ms is not None
        limiter_wait_ms = timing.limiter_wait_ms
        # Filter sensitive headers (Set-Cookie, WWW-Authenticate, etc.) at
        # the DTO boundary — same pattern as AuditedHTTPClient.
        resp_headers = {
            name: known_sent_values.replaced_text(value) for name, value in filter_response_headers(response.headers.multi_items()).items()
        }

        # Handle redirects — reject, don't follow
        if 300 <= response.status_code < 400:
            raise DataverseClientError(
                f"Redirect response ({response.status_code}) from Dataverse — "
                f"redirects are not followed (SSRF protection). "
                f"Location: {resp_headers.get('location', 'absent')}",
                retryable=False,
                status_code=response.status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            )

        # Non-success status → classify error
        if response.status_code < 200 or response.status_code >= 300:
            raise self._classify_error(
                response.status_code,
                resp_headers,
                latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            )

        # A successful PATCH may have no representation to decode.
        if has_no_content(response) or not response.content:
            if method != "PATCH":
                raise DataverseClientError(
                    f"Dataverse GET returned HTTP {response.status_code} with no body",
                    retryable=False,
                    status_code=response.status_code,
                    latency_ms=latency_ms,
                    limiter_wait_ms=limiter_wait_ms,
                    request_url=url,
                    request_headers=fingerprinted,
                )
            return DataversePageResponse(
                status_code=response.status_code,
                rows=[],
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                headers=resp_headers,
                request_headers=fingerprinted,
                request_url=url,
                next_link=None,
                paging_cookie=None,
                more_records=None,  # No body → no morerecords field to record
            )

        # Tier 3 boundary: parse JSON strictly
        try:
            text = known_sent_values.replaced_text(decode_response_text(response, media="json"))
        except (MalformedResponseError, ResponseRefusedError) as exc:
            raise DataverseClientError(
                f"Invalid JSON from Dataverse: {exc}",
                retryable=False,
                error_category=exc.reason.value,
                status_code=response.status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            ) from exc
        parsed, error = parse_json_strict(text)
        if error is not None:
            raise DataverseClientError(
                f"Invalid JSON from Dataverse: {error}",
                retryable=False,
                status_code=response.status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            )

        # Validate response structure
        if not isinstance(parsed, dict):
            raise DataverseClientError(
                f"Expected JSON object from Dataverse, got {type(parsed).__name__}",
                retryable=False,
                status_code=response.status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            )

        # Extract rows from "value" array (queries) or treat as single-item
        rows: list[dict[str, Any]]
        if "value" in parsed:
            value = parsed["value"]
            if not isinstance(value, list):
                raise DataverseClientError(
                    f"Expected 'value' to be an array, got {type(value).__name__}",
                    retryable=False,
                    status_code=response.status_code,
                    latency_ms=latency_ms,
                    limiter_wait_ms=limiter_wait_ms,
                    request_url=url,
                    request_headers=fingerprinted,
                )
            # Tier 3 boundary: validate each item is a dict. Non-dict elements
            # (strings, ints, nulls) in the value array are malformed responses
            # from Dataverse that would bypass downstream row processing.
            for i, item in enumerate(value):
                if not isinstance(item, dict):
                    raise DataverseClientError(
                        f"Expected 'value[{i}]' to be a JSON object, got {type(item).__name__}",
                        retryable=False,
                        status_code=response.status_code,
                        latency_ms=latency_ms,
                        limiter_wait_ms=limiter_wait_ms,
                        request_url=url,
                        request_headers=fingerprinted,
                    )
            rows = value
        elif page_number is not None:
            raise DataverseClientError(
                f"Dataverse page {page_number} returned HTTP {response.status_code} without a 'value' array",
                retryable=False,
                status_code=response.status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            )
        else:
            # Single record response (e.g., PATCH upsert returns the record)
            rows = [parsed]

        # Extract pagination metadata
        next_link = parsed.get("@odata.nextLink")
        if next_link is not None and not isinstance(next_link, str):
            raise DataverseClientError(
                f"Expected '@odata.nextLink' to be a string, got {type(next_link).__name__}",
                retryable=False,
                status_code=response.status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            )

        # FetchXML paging cookie
        paging_cookie = parsed.get("@Microsoft.Dynamics.CRM.fetchxmlpagingcookie")
        if paging_cookie is not None and not isinstance(paging_cookie, str):
            raise DataverseClientError(
                f"Expected '@Microsoft.Dynamics.CRM.fetchxmlpagingcookie' to be a string, got {type(paging_cookie).__name__}",
                retryable=False,
                status_code=response.status_code,
                latency_ms=latency_ms,
                limiter_wait_ms=limiter_wait_ms,
                request_url=url,
                request_headers=fingerprinted,
            )

        more_records_raw = parsed.get("@Microsoft.Dynamics.CRM.morerecords")
        if more_records_raw is not None:
            # Tier 3 boundary: Dataverse returns morerecords as string "true"/"false"
            # or bool. bool("false") == True in Python — must parse explicitly.
            if isinstance(more_records_raw, bool):
                more_records = more_records_raw
            elif isinstance(more_records_raw, str):
                lower = more_records_raw.lower()
                if lower == "true":
                    more_records = True
                elif lower == "false":
                    more_records = False
                else:
                    raise DataverseClientError(
                        "'@Microsoft.Dynamics.CRM.morerecords' has unexpected string value — expected 'true' or 'false'",
                        retryable=False,
                        status_code=response.status_code,
                        latency_ms=latency_ms,
                        limiter_wait_ms=limiter_wait_ms,
                        request_url=url,
                        request_headers=fingerprinted,
                    )
            else:
                raise DataverseClientError(
                    f"'@Microsoft.Dynamics.CRM.morerecords' has unexpected type "
                    f"{type(more_records_raw).__name__} — expected bool or string",
                    retryable=False,
                    status_code=response.status_code,
                    latency_ms=latency_ms,
                    limiter_wait_ms=limiter_wait_ms,
                    request_url=url,
                    request_headers=fingerprinted,
                )
        else:
            # Field absent — record the absence, don't infer here.
            # OData queries don't include morerecords (uses nextLink instead).
            # FetchXML final pages omit it too; paginate_fetchxml interprets
            # absence against the documented FetchXML contract.
            more_records = None

        return DataversePageResponse(
            status_code=response.status_code,
            rows=rows,
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            headers=resp_headers,
            request_headers=fingerprinted,
            request_url=url,
            next_link=next_link,
            paging_cookie=paging_cookie if next_link is None else None,
            more_records=more_records,
        )

    def get_page(
        self, url: str, *, annotations: tuple[str, ...] = (), before_send: Callable[[], None] | None = None, page_number: int | None = None
    ) -> DataversePageResponse:
        """Fetch a single page of data from Dataverse.

        Args:
            url: Full URL to fetch
            annotations: Instance annotations to request via the Prefer header
            before_send: Member authority check on each GET, including retries
            page_number: One-based for collection reads, absent for individual lookups

        Returns:
            DataversePageResponse with validated page data

        Raises:
            DataverseClientError: For protocol-level errors
        """
        extra_headers = _include_annotations_headers(annotations)
        return self._send_with_throttle_retry(
            lambda: self._execute_request("GET", url, extra_headers=extra_headers, before_send=before_send, page_number=page_number)
        )

    def upsert(self, url: str, body: dict[str, object], *, before_send: Callable[[], None] | None = None) -> DataversePageResponse:
        """PATCH upsert a record to Dataverse.

        Args:
            url: Full URL including entity and key (e.g., /api/data/v9.2/contacts(key=val))
            body: JSON body to send
            before_send: Member authority check on each PATCH, including retries

        Returns:
            DataversePageResponse (typically 204 with empty rows)

        Raises:
            DataverseClientError: For protocol-level errors
        """
        return self._send_with_throttle_retry(lambda: self._execute_request("PATCH", url, json_body=body, before_send=before_send))

    def paginate_odata(
        self, initial_url: str | DataversePageResponse, *, annotations: tuple[str, ...] = (), before_send: Callable[[], None] | None = None
    ) -> Iterator[DataversePageResponse]:
        """Paginate through structured OData query results.

        Follows @odata.nextLink URLs with SSRF validation and IP-pinning
        at each hop. Terminates when no nextLink is present or after
        consecutive empty pages (empty-page guard).

        Args:
            initial_url: First page URL or the page already fetched by a member lookup
            before_send: Member authority check for every subsequent send and retry
            annotations: Instance annotations to request on every page
                (e.g. ``OData.Community.Display.V1.FormattedValue``)

        Yields:
            DataversePageResponse per page

        Raises:
            DataverseClientError: On SSRF validation failure, empty-page guard,
                or protocol errors
        """
        url = initial_url
        consecutive_empty = 0
        current_page = 1
        followed_next_links: set[str] = set()

        while True:
            if isinstance(url, DataversePageResponse):
                page = url
            else:
                page = self.get_page(url, annotations=annotations, before_send=before_send, page_number=current_page)
            yield page

            # No more pages
            if page.next_link is None:
                break

            # Empty-page guard
            if not page.rows:
                consecutive_empty += 1
                if consecutive_empty >= _MAX_CONSECUTIVE_EMPTY_PAGES:
                    raise DataverseClientError(
                        f"Pagination terminated: {_MAX_CONSECUTIVE_EMPTY_PAGES} consecutive "
                        f"empty pages received from Dataverse. This may indicate a server-side "
                        f"edge condition producing nextLink URLs with no data.",
                        retryable=False,
                        error_category="empty_page_guard",
                        status_code=page.status_code,
                        latency_ms=page.latency_ms,
                        limiter_wait_ms=page.limiter_wait_ms,
                        request_url=page.request_url,
                        request_headers=page.request_headers,
                    )
            else:
                consecutive_empty = 0

            # The nextLink is Tier-3 data and the next request carries this
            # environment's bearer token, so it must stay on the configured
            # environment's https origin. The family-wide domain allowlist
            # alone admits plaintext http and every other tenant's host.
            if _https_origin(page.next_link) != self._environment_origin:
                raise DataverseClientError(
                    f"@odata.nextLink {fingerprint_url(page.next_link)!r} is not on the configured "
                    f"environment's https origin — refusing to send credentials to it. "
                    f"Possible SSRF attempt via @odata.nextLink redirection.",
                    retryable=False,
                    error_category="ssrf_rejected",
                    request_url=page.next_link,
                )

            if page.next_link in followed_next_links:
                raise DataverseClientError(
                    f"Pagination terminated: @odata.nextLink {fingerprint_url(page.next_link)!r} was already followed in this read.",
                    retryable=False,
                    error_category="repeated_next_link",
                    status_code=page.status_code,
                    latency_ms=page.latency_ms,
                    limiter_wait_ms=page.limiter_wait_ms,
                    request_url=page.request_url,
                    request_headers=page.request_headers,
                )
            followed_next_links.add(page.next_link)
            url = page.next_link
            current_page += 1

    def paginate_fetchxml(
        self,
        entity_set_name: str,
        fetch_xml: str,
        *,
        annotations: tuple[str, ...] = (),
    ) -> Iterator[DataversePageResponse]:
        """Paginate through FetchXML query results.

        Uses paging cookie mechanism: injects cookie and page number into
        the <fetch> element via xml.etree.ElementTree (XML-safe injection).
        Parses the XML once upfront and mutates the ET root between pages to
        avoid re-parsing on every iteration.

        Args:
            entity_set_name: Dataverse EntitySetName for URL construction
            fetch_xml: FetchXML query string
            annotations: Instance annotations to request in addition to the
                FetchXML paging annotations, in the same Prefer header

        Yields:
            DataversePageResponse per page

        Raises:
            DataverseClientError: On XML parse error, root element validation
                failure, or protocol errors
        """
        # Parse once — validated at config time, but guard here for safety
        try:
            root = ET.fromstring(fetch_xml)
        except ET.ParseError as exc:
            raise DataverseClientError(
                f"Failed to parse FetchXML for pagination: {exc}",
                retryable=False,
            ) from exc

        if root.tag != "fetch":
            raise DataverseClientError(
                f"FetchXML root element must be <fetch>, got <{root.tag}>. Paging cookie injection requires a valid FetchXML structure.",
                retryable=False,
            )

        current_page = 1
        page_annotations = _FETCHXML_PAGING_ANNOTATIONS + annotations

        def fetch_current(page_number: int) -> DataversePageResponse:
            encoded_xml = urllib.parse.quote(ET.tostring(root, encoding="unicode"))
            url = f"{self._environment_url}/api/data/{self._api_version}/{entity_set_name}?fetchXml={encoded_xml}"
            return self.get_page(url, annotations=page_annotations, page_number=page_number)

        while True:
            page = fetch_current(current_page)
            yield page

            # Check if more records exist. Per the Dataverse Web API contract
            # the final page carries neither morerecords nor the paging
            # cookie, so an absent morerecords means end of results. A cookie
            # without morerecords matches no documented page shape.
            if page.more_records is None:
                if page.paging_cookie is not None:
                    raise DataverseClientError(
                        "FetchXML response has a paging cookie but no "
                        "'@Microsoft.Dynamics.CRM.morerecords' field — the documented final "
                        "page carries neither annotation, so pagination state is contradictory.",
                        retryable=False,
                        error_category="protocol_violation",
                        status_code=page.status_code,
                        latency_ms=page.latency_ms,
                        limiter_wait_ms=page.limiter_wait_ms,
                        request_url=page.request_url,
                        request_headers=page.request_headers,
                    )
                # Page-1 truncation guard. A server or proxy that ignored the
                # Prefer header returns a full first page with no annotations,
                # which is indistinguishable from a complete result set. Once
                # any page carries annotations, Prefer is known to be honoured,
                # so only page 1 is exposed. Probe page 2 once with simple
                # paging (page number, no cookie). Only an empty probe
                # without a continuation confirms the end of results.
                if current_page == 1 and _fetchxml_page_one_may_be_truncated(root, len(page.rows)):
                    root.set("page", "2")
                    probe = fetch_current(2)
                    if probe.rows or probe.announces_more:
                        answer = "returned rows" if probe.rows else "returned no rows but indicated more records"
                        raise DataverseClientError(
                            "FetchXML pagination: paging annotations not honoured; refusing to truncate. "
                            "Page 1 was full with no '@Microsoft.Dynamics.CRM.morerecords' annotation, "
                            f"but a simple-paging probe for page 2 {answer}.",
                            retryable=False,
                            error_category="protocol_violation",
                            status_code=probe.status_code,
                            latency_ms=probe.latency_ms,
                            limiter_wait_ms=probe.limiter_wait_ms,
                            request_url=probe.request_url,
                            request_headers=probe.request_headers,
                        )
                    yield probe
                break
            if not page.more_records:
                break

            # Tier 3 boundary: morerecords=True with no paging cookie is a
            # contradictory signal — Dataverse claims more data exists but
            # provides no mechanism to retrieve it. Surface as protocol error
            # rather than silently truncating the result set.
            if page.paging_cookie is None:
                raise DataverseClientError(
                    "FetchXML pagination: morerecords=True but no paging cookie provided. "
                    "Cannot retrieve remaining pages — refusing to silently truncate results.",
                    retryable=False,
                    error_category="protocol_violation",
                    status_code=page.status_code,
                    latency_ms=page.latency_ms,
                    limiter_wait_ms=page.limiter_wait_ms,
                    request_url=page.request_url,
                    request_headers=page.request_headers,
                )

            # Inject paging cookie into the existing ET root.
            # The paging cookie is Tier 3 data — ET.set() handles
            # attribute escaping automatically (no string formatting).
            decoded_cookie = _extract_fetchxml_paging_cookie(page, page.paging_cookie)

            current_page += 1
            root.set("paging-cookie", decoded_cookie)
            root.set("page", str(current_page))

    def reconstruct_credential(
        self,
        auth_config: DataverseAuthConfig,
    ) -> None:
        """Reconstruct the credential for 401 retry.

        azure-identity's get_token() does not expose a force_refresh parameter.
        The only reliable way to force re-authentication is credential reconstruction.

        Args:
            auth_config: Auth configuration to rebuild from
        """
        self._credential = auth_config.create_credential()
        self._auth_retried = True

    def close(self) -> None:
        """Release HTTP client resources."""
        self._client.close()
