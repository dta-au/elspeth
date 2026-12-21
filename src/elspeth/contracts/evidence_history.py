"""Capture complete histories from producer-owned groups before verdict assembly."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Never, cast

from elspeth.contracts.credential_material import find_credential_material, is_credential_match
from elspeth.contracts.errors import RejectedAttempt, TransformEvidenceViolation
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT, scrub_transform_detail

type _Page = dict[str, str | int | None | list[dict[str, str]]]


def _invalid_history() -> Never:
    try:
        raise TransformEvidenceViolation("Invalid transform history") from None
    except TransformEvidenceViolation as refusal:
        refusal.__context__ = None
        raise


def _rejections(by_query: Sequence[Sequence[RejectedAttempt]], max_attempts: int) -> str:
    if type(max_attempts) is not int or max_attempts < 1 or type(by_query) not in (tuple, list):
        raise ValueError
    attempts: list[RejectedAttempt] = []
    for group in by_query:
        if type(group) not in (tuple, list) or len(group) > max_attempts:
            raise ValueError
        attempts.extend(group)
    if not attempts:
        raise ValueError
    clean = scrub_transform_detail("rejected_attempts", attempts)
    if type(clean) is not list:
        raise ValueError
    seen: set[str] = set()
    for attempt in clean:
        call_id = attempt["call_id"]
        if call_id == REDACTED_SECRET_TEXT or call_id in seen:
            raise ValueError
        seen.add(call_id)
    return canonical_json(clean)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class RejectionHistory:
    """Use actual query groups in declaration order, or one engine retry group.

    Construct only when rejections occurred. Successful metadata and errors
    use the same member. The byte increment includes a leading comma.
    """

    array_json: str
    additional_bytes: int

    def __init__(self, by_query: Sequence[Sequence[RejectedAttempt]], *, max_attempts: int) -> None:
        try:
            text = _rejections(by_query, max_attempts)
            size = len(b',"rejected_attempts":') + len(text.encode("utf-8"))
        except Exception:
            _invalid_history()
        object.__setattr__(self, "array_json", text)
        object.__setattr__(self, "additional_bytes", size)


def _check_text(raw: str, clean: str) -> None:
    # The legacy scrubber represents both a real match and a failed scan
    # with the same sentinel. Only a real match can authorize redaction.
    if clean == REDACTED_SECRET_TEXT:
        finding = find_credential_material(raw, purpose="conservative")
        if raw != clean and (finding is None or not is_credential_match(finding)):
            raise ValueError


def _pages(pages: list[_Page], max_pages: int) -> str:
    if type(max_pages) is not int or not 1 <= max_pages <= 100 or type(pages) is not list or not 1 <= len(pages) <= max_pages:
        raise ValueError
    detail = scrub_transform_detail("response", {"pagination_pages": pages})
    if type(detail) is not dict:
        raise ValueError
    clean = detail["pagination_pages"]
    for number, (raw, page) in enumerate(zip(pages, clean, strict=True), 1):
        # The closed page grammar has already validated plain types, ordered
        # page numbers and the complete per-header and per-link limits.
        # Both references are VARCHAR(256) on the recorded HTTP call.
        for key in ("request_ref", "response_ref"):
            if not 0 < len(cast(str, raw[key])) <= 256 or page[key] == REDACTED_SECRET_TEXT:
                raise ValueError
        if raw["next_source"] != pages[0]["next_source"]:
            raise ValueError
        stop = raw["stop"]
        if number < len(pages) and stop != "followed":
            raise ValueError
        # A failed fetch can leave 'followed' as the last delivered page.
        if stop == "followed" and number >= max_pages:
            raise ValueError
        if stop == "max_pages" and number != max_pages:
            raise ValueError
        if stop in ("followed", "cycle", "max_pages") and not raw["selected_next_url"]:
            raise ValueError
        for key in ("request_url", "final_url", "selected_next_url"):
            value = page[key]
            if isinstance(value, str):
                _check_text(cast(str, raw[key]), value)
        originals = cast(list[dict[str, str]], raw["link_evidence"])
        links = cast(list[dict[str, str]], page["link_evidence"])
        for original, link in zip(originals, links, strict=True):
            if "value" in link:
                _check_text(original["value"], link["value"])
    return canonical_json(clean)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class PaginationHistory:
    """Use delivered PageProvenance.to_audit records, never a result's response.

    Charge additional_bytes inside success metadata, or response_bytes for
    the entire response member in an error. Both assume a nonempty parent.
    """

    array_json: str
    additional_bytes: int
    response_bytes: int

    def __init__(self, pages: list[_Page], *, max_pages: int) -> None:
        try:
            text = _pages(pages, max_pages)
            size = len(b',"pagination_pages":') + len(text.encode("utf-8"))
        except Exception:
            _invalid_history()
        object.__setattr__(self, "array_json", text)
        object.__setattr__(self, "additional_bytes", size)
        object.__setattr__(self, "response_bytes", size + len(b'"response":{}'))
