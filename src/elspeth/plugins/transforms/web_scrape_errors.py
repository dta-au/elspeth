"""Error hierarchy for web scraping transform.

Follows LLM plugin pattern: retryable errors are re-raised for engine
RetryManager, non-retryable errors return TransformResult.error().
"""

from collections.abc import Callable, Mapping, Sequence
from ipaddress import IPv4Network, IPv6Network
from types import MappingProxyType
from typing import TYPE_CHECKING

from pydantic import JsonValue

from elspeth.contracts.audit import NodeState, NodeStateFailed
from elspeth.contracts.call_mode import CallModeSession, SourceRequestNotSentError
from elspeth.contracts.enums import CallType, RunMode
from elspeth.contracts.errors import (
    AuditIntegrityError,
    FrameworkBugError,
    PluginRetryableError,
    TransformErrorCategory,
    TransformErrorReason,
)
from elspeth.contracts.http_policy import DNSFailureKind, SSRFRefusalKind
from elspeth.contracts.recorded_error import read_node_error
from elspeth.contracts.uri import HttpTarget
from elspeth.core.security.web import NetworkError as SSRFNetworkError
from elspeth.core.security.web import SSRFBlockedError as PolicySSRFBlockedError
from elspeth.core.security.web import recorded_resolution_refusal, validate_url_for_ssrf

if TYPE_CHECKING:
    from elspeth.contracts.contexts import TransformContext
    from elspeth.plugins.transforms.web_scrape_pagination import PageProvenance


class WebScrapeError(PluginRetryableError):
    """Base error for web scrape transform."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message, retryable=retryable)
        self.pagination_pages: tuple[PageProvenance, ...] = ()

    def to_transform_error_reason(self, reason: TransformErrorCategory) -> TransformErrorReason:
        """Carry this attempt's delivered pages through the engine's final routing decision."""
        details = super().to_transform_error_reason(reason)
        if self.pagination_pages:
            details["response"] = {"pagination_pages": [page.to_audit() for page in self.pagination_pages]}
        return details


# Retryable errors (re-raise for engine retry)


class RateLimitError(WebScrapeError):
    """HTTP 429 or rate limit exceeded."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=True)


class NetworkError(WebScrapeError):
    """Network/connection errors (DNS, timeout, connection refused)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=True)


class ServerError(WebScrapeError):
    """HTTP 5xx server errors."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=True)


# Non-retryable errors (return TransformResult.error())


class NotFoundError(WebScrapeError):
    """HTTP 404 Not Found."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class ForbiddenError(WebScrapeError):
    """HTTP 403 Forbidden."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class UnauthorizedError(WebScrapeError):
    """HTTP 401 Unauthorized."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class InvalidURLError(WebScrapeError):
    """Malformed or invalid URL."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class SSRFBlockedError(WebScrapeError):
    """URL resolves to blocked IP range (private, loopback, cloud metadata)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


class ClientError(WebScrapeError):
    """Generic HTTP 4xx client error not covered by a specific arm.

    retryable=True for 408 Request Timeout (server may be temporarily
    overloaded); retryable=False for all other unenumerated 4xx codes.
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message, retryable=retryable)


# Value-free audit text for a row URL refused before any fetch. The refusing
# exceptions' own text names the URL, its scheme, host, hash or the address it
# resolved to — row data, which stays in the row carrier and never enters the
# reason. The policy's structured ``kind`` travels as ``cause`` (which check
# refused: always-blocked vs blocked range, malformed, forbidden scheme, ...)
# with fixed instructions per kind.
URL_POLICY_REFUSAL_TEXT: Mapping[SSRFRefusalKind | DNSFailureKind, str] = MappingProxyType(
    {
        "origin_not_allowed": "the row's URL origin is not allowed",
        "malformed_url": (
            "Malformed row URL. Remove surrounding whitespace and control characters. "
            "Use / between path segments. Encode spaces as %20, literal backslashes as %5C "
            "and literal percent signs as %25. Keep valid escapes unchanged."
        ),
        "invalid_port": "the row's URL has an invalid port",
        "missing_scheme": "the row's URL has no scheme (expected http:// or https://)",
        "credentials_in_url": "the row's URL carries credentials, which are not allowed",
        "forbidden_scheme": "the row's URL uses a forbidden scheme (only http and https are allowed)",
        "missing_hostname": "the row's URL has no hostname",
        "port_zero": "the row's URL uses port 0, which is not allowed",
        "unparseable_ip": "the row's URL host resolved to an unparseable address",
        "always_blocked_range": "the row's URL host resolves to an always-blocked address range",
        "blocked_range": "the row's URL host resolves to a blocked address range",
        "archived_request_mismatch": "the row's URL does not match the archived request",
        "dns_failed": "the row's URL host could not be resolved",
        "dns_capacity_exhausted": "DNS resolution capacity was exhausted",
        "dns_timeout": "DNS resolution of the row's URL host timed out",
        "dns_no_addresses": "the row's URL host resolved to no addresses",
    }
)
URL_NOT_A_STRING = "the row's URL value is not a string"
URL_FIELD_MISSING = "the row has no URL field"


def row_url_policy_refusal(exc: PolicySSRFBlockedError | SSRFNetworkError | None) -> TransformErrorReason:
    """The validation_failed reason for a row URL the SSRF policy or DNS refused.

    None is a verify row whose URL is no longer refused. The source run has no
    request for it, so verify cannot send one.
    """
    if exc is None:
        return {
            "reason": "validation_failed",
            "error": "the row's URL host resolves now, but the source run has no request for it",
            "error_type": "VerificationMismatchError",
        }
    return {
        "reason": "validation_failed",
        "error": URL_POLICY_REFUSAL_TEXT[exc.kind],
        "error_type": type(exc).__name__,
        "cause": exc.kind,
    }


def _recorded_pages(reason: Mapping[str, JsonValue]) -> list[dict[str, JsonValue]]:
    """The delivered pages which a recorded reason names. A page without its evidence is corrupt."""
    if "response" not in reason:
        return []
    response = reason["response"]
    pages = response["pagination_pages"] if type(response) is dict and "pagination_pages" in response else None
    if type(pages) is not list or not pages:
        raise AuditIntegrityError("The recorded row failure lacks its delivered pages")
    found: list[dict[str, JsonValue]] = []
    for page in pages:
        if type(page) is not dict or not {"request_ref", "response_ref", "stop"} <= page.keys():
            raise AuditIntegrityError("The recorded row failure lacks its delivered pages")
        found.append(page)
    return found


def _same_pages(recorded: Sequence[Mapping[str, JsonValue]], pages: Sequence[PageProvenance], *, mode: RunMode) -> bool:
    """Whether the row delivered exactly the recorded pages.

    Replay delivers the recorded content. Verify compares the content of each page with its call.
    """
    if len(recorded) != len(pages):
        return False
    return mode is RunMode.VERIFY or all(
        (entry["request_ref"], entry["response_ref"]) == (page.request_ref, page.response_ref)
        for entry, page in zip(recorded, pages, strict=True)
    )


def repeat_url_refusal(
    unsent: SourceRequestNotSentError,
    target: HttpTarget,
    ctx: TransformContext,
    *,
    allowed_ranges: Sequence[IPv4Network | IPv6Network],
    pages: Sequence[PageProvenance] = (),
) -> PolicySSRFBlockedError | SSRFNetworkError | None:
    """The refusal of a row whose source row failed before it requested this URL.

    Replay repeats the recorded refusal. Verify looks the name up again, as it
    does for a row with a recorded address, and returns the current refusal, or
    None if the name resolves to an allowed address now. If the outcome differs,
    it records the mismatch. The row fails in each case; no request is sent.
    The source row must have recorded a refusal by name resolution after exactly
    the pages before this one, and have a call for each. Anything else is a
    missing request record.
    """
    recorded: PolicySSRFBlockedError | SSRFNetworkError | None = None
    state = unsent.state
    if type(state) is NodeStateFailed and state.error_json is not None and unsent.recorded_calls == len(pages):
        reason = read_node_error(state.error_json)
        if (
            "reason" in reason
            and reason["reason"] == "validation_failed"
            and "error_type" in reason
            and "cause" in reason
            and (refusal := recorded_resolution_refusal(reason["cause"], "Recorded URL refusal")) is not None
            and reason["error_type"] == type(refusal).__name__
            and _same_pages(_recorded_pages(reason), pages, mode=unsent.mode)
        ):
            recorded = refusal
    if recorded is None:
        raise AuditIntegrityError("The source row has neither a request nor a recorded refusal for this URL") from unsent
    if unsent.mode is RunMode.REPLAY:
        return recorded
    session, state_id = _call_mode(ctx)
    try:
        validate_url_for_ssrf(target, allowed_ranges=allowed_ranges)
    except (PolicySSRFBlockedError, SSRFNetworkError) as live:
        if live.kind != recorded.kind:
            session.record_row_mismatch(current_state_id=state_id)
        return live
    session.record_row_mismatch(current_state_id=state_id)
    return None


def _call_mode(ctx: TransformContext) -> tuple[CallModeSession, str]:
    if ctx.call_mode_session is None or ctx.state_id is None:
        raise FrameworkBugError("Replay and verify need a call session and a state")
    return ctx.call_mode_session, ctx.state_id


def page_time_limit_reason() -> TransformErrorReason:
    """The reason for a row whose pages took longer than the elapsed-time limit."""
    return {"reason": "pagination_limit_exceeded", "error": "elapsed time limit exceeded", "cause": "elapsed_time"}


def _recorded_page_time_limit(state: NodeState, *, recorded_calls: Callable[[], int]) -> list[dict[str, JsonValue]] | None:
    """The delivered pages, if the elapsed time stopped the source row."""
    if type(state) is not NodeStateFailed or state.error_json is None:
        return None
    reason = read_node_error(state.error_json)
    if "reason" not in reason or reason["reason"] != "pagination_limit_exceeded":
        return None
    cause = reason["cause"] if "cause" in reason else None
    if cause in ("body_size", "output_size"):
        return None  # Both follow from the recorded pages.
    if cause != "elapsed_time":
        raise AuditIntegrityError("The recorded pagination limit does not say which limit it was")
    pages = _recorded_pages(reason)
    # A row which followed its last page requested one more, which used up the time.
    if not pages or recorded_calls() != len(pages) + (pages[-1]["stop"] == "followed"):
        raise AuditIntegrityError("The recorded page time limit does not agree with the recorded requests")
    return pages


class PageTimeLimit:
    """The elapsed-time limit of one paginated row.

    A live run measures the time. Replay and verify stop a walk where the source
    run stopped it, and nowhere else: their own speed says nothing about the
    recorded pages, and the source run has no later page to compare.
    """

    def __init__(self, seconds: float, *, clock: Callable[[], float], started: float, ctx: TransformContext) -> None:
        self._seconds = seconds
        self._clock = clock
        self._started = started
        self._ctx = ctx
        self._live = ctx.call_mode_session is None
        self._recorded: list[dict[str, JsonValue]] | None = None
        if not self._live:
            session, state_id = _call_mode(ctx)
            self._recorded = _recorded_page_time_limit(
                session.source_node_state(current_state_id=state_id),
                recorded_calls=lambda: session.source_call_count(call_type=CallType.HTTP, current_state_id=state_id),
            )

    def reached(self, pages: Sequence[PageProvenance]) -> bool:
        """Whether the row stops after these pages."""
        if self._live:
            return self._clock() - self._started > self._seconds
        recorded = self._recorded
        if recorded is None or len(pages) < len(recorded):
            return False
        session, state_id = _call_mode(self._ctx)
        stop = recorded[-1]["stop"]
        if _same_pages(recorded, pages, mode=session.mode):
            if str(pages[-1].stop) == stop:
                return True
            if stop == "followed":
                return False
        if session.mode is RunMode.REPLAY:
            raise AuditIntegrityError("The recorded page time limit does not agree with the recorded pages")
        # A page differs now. The source run has no later page to compare.
        session.record_row_mismatch(current_state_id=state_id)
        return True

    def remaining(self) -> float:
        """The time left for the next page. A page which the source run requested has the whole limit."""
        return self._seconds - (self._clock() - self._started) if self._live else self._seconds


def row_url_value_refusal(message: str, exc: KeyError | TypeError) -> TransformErrorReason:
    """The validation_failed reason for a row whose URL field is absent or not a string."""
    return {"reason": "validation_failed", "error": message, "error_type": type(exc).__name__}
