"""Audit credential scrubbing backed by the shared credential classifier."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final, TypeGuard, cast, get_args

from elspeth.contracts.credential_material import (
    REDACTED_CREDENTIAL_TEXT,
    scrub_credential_material,
)
from elspeth.contracts.malformed_response import NOT_RETAINED_REASONS, MalformedResponseReason, ResponseRefusedReason

if TYPE_CHECKING:
    from elspeth.contracts.errors import RejectedAttempt, TransformErrorReason

# Stable public sentinel retained for audit readers.
REDACTED_SECRET_TEXT: Final[str] = REDACTED_CREDENTIAL_TEXT
_CREDENTIAL_SCRUB_FAILURE: Final[dict[str, str]] = {"_redaction_status": "credential_scrub_failure"}


def scrub_payload_for_audit(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return a deep-copied credential-redacted audit payload."""
    scrubbed = scrub_credential_material(payload)
    if type(scrubbed) is dict:
        return cast(dict[str, Any], scrubbed)
    return dict(_CREDENTIAL_SCRUB_FAILURE)


def scrub_text_for_audit(text: str) -> str:
    """Return fixed-sentinel text when the shared classifier recognizes it."""
    return cast(str, scrub_credential_material(text))


def render_exception_for_audit(exc: BaseException) -> str:
    """Keep a usable, scrubbed message even when a plugin cannot format its error."""
    try:
        message = scrub_text_for_audit(str(exc))
        return message if message.strip() else type(exc).__name__
    except BaseException:
        # Failure reporting must preserve the exception that caused it.
        return type(exc).__name__


def _plain_record(value: object, *fields: str) -> TypeGuard[dict[str, object]]:
    """Only traverse exact built-in evidence records outside the general scrub budget."""
    return type(value) is dict and len(value) == len(fields) and all(type(key) is str and key in fields for key in value)


def _scrub_rejected_attempts(attempts: object) -> list[RejectedAttempt] | None:
    """Rebuild only fixed-shape generation evidence, with each call ID scrubbed."""
    # The exception contracts themselves import the audit scrubber.
    from elspeth.contracts.generation import GenerationReason

    if type(attempts) is not list:
        return None
    reasons = get_args(GenerationReason)
    result: list[RejectedAttempt] = []
    for attempt in attempts:
        if not _plain_record(attempt, "call_id", "reason"):
            return None
        call_id, category = attempt["call_id"], attempt["reason"]
        # Landscape calls.call_id is VARCHAR(64).
        if type(call_id) is not str or not 0 < len(call_id) <= 64 or type(category) is not str or category not in reasons:
            return None
        result.append({"call_id": scrub_text_for_audit(call_id), "reason": category})
    return result


_PAGE_STOPS: Final[frozenset[str]] = frozenset(
    {"followed", "not_followed", "no_next", "cycle", "max_pages", "unaccepted_status", *ResponseRefusedReason, *MalformedResponseReason}
)
_LINK_REASONS: Final[frozenset[str]] = frozenset({*NOT_RETAINED_REASONS, MalformedResponseReason.CONTENT_INVALID})
_PAGE_TEXT_FIELDS: Final = ("request_url", "final_url", "request_ref", "response_ref")
# Twice the longest URL the scraper follows. Fingerprinting and encoding lengthen one.
_MAX_PAGE_TEXT: Final = 16_384
type _PageField = str | int | None | list[dict[str, str]]
type ScrubbedTransformDetail = list[RejectedAttempt] | dict[str, list[dict[str, _PageField]]]


def _scrub_page_links(links: object) -> list[dict[str, str]] | None:
    """Bound each retained value and the complete Link header as at admission."""
    # Link parsing admits at most 65,536 characters including delimiters.
    if type(links) is not list or len(links) > 65_536:
        return None
    remaining = 65_536 - max(0, len(links) - 1)
    result: list[dict[str, str]] = []
    for entry in links:
        if _plain_record(entry, "value"):
            value = entry["value"]
            if type(value) is not str or not 0 < len(value) <= min(4096, remaining):
                return None
            remaining -= len(value)
            result.append({"value": scrub_text_for_audit(value)})
        elif _plain_record(entry, "reason"):
            reason = entry["reason"]
            if type(reason) is not str or reason not in _LINK_REASONS:
                return None
            result.append({"reason": reason})
        else:
            return None
    return result


def _scrub_pagination_pages(pages: object) -> list[dict[str, _PageField]] | None:
    """Keep the ordered PageProvenance.to_audit records within the pagination limits."""
    if type(pages) is not list or not 1 <= len(pages) <= 100:
        return None
    result: list[dict[str, _PageField]] = []
    for number, page in enumerate(pages, 1):
        if not _plain_record(page, *_PAGE_TEXT_FIELDS, "number", "body_bytes", "next_source", "selected_next_url", "stop", "link_evidence"):
            return None
        size, source, selected, stop = page["body_bytes"], page["next_source"], page["selected_next_url"], page["stop"]
        if (
            type(page["number"]) is not int
            or page["number"] != number
            or type(size) is not int
            or size < 0
            or type(source) is not str
            or source not in ("link_header", "next_link_css")
            or type(stop) is not str
            or stop not in _PAGE_STOPS
            or any(
                type(text) is not str or len(text) > _MAX_PAGE_TEXT
                for text in (*(page[key] for key in _PAGE_TEXT_FIELDS), "" if selected is None else selected)
            )
        ):
            return None
        links = _scrub_page_links(page["link_evidence"])
        if links is None:
            return None
        clean = scrub_payload_for_audit({**page, "link_evidence": []})
        if "link_evidence" not in clean:
            return None
        clean["link_evidence"] = links
        result.append(clean)
    return result


def scrub_transform_detail(name: str, value: object) -> ScrubbedTransformDetail | None:
    """Detach the two closed record shapes with their own evidence budgets."""
    if name == "rejected_attempts":
        return _scrub_rejected_attempts(value)
    if name == "response" and _plain_record(value, "pagination_pages"):
        pages = _scrub_pagination_pages(value["pagination_pages"])
        if pages is not None:
            return {"pagination_pages": pages}
    return None


def scrub_transform_error_reason(reason: TransformErrorReason) -> TransformErrorReason:
    """Return ``reason`` with credential-bearing control evidence redacted."""
    # Always detach the evidence. Equality could invoke row-defined methods.
    scrubbed = scrub_payload_for_audit(reason)
    # Per-query and per-page budgets can add up to more than the generic traversal limit.
    # Keep the generic result unless every entry has the owned, bounded shape.
    if type(reason) is dict:
        for name, value in reason.items():
            if type(name) is str and name in scrubbed:
                detail = scrub_transform_detail(name, value)
                if detail is not None:
                    scrubbed[name] = detail
    return cast("TransformErrorReason", scrubbed)
