"""Complete histories are owned at page capture and before per-query flattening."""

from __future__ import annotations

import json
from typing import Any

import pytest

from elspeth.contracts import credential_material
from elspeth.contracts.errors import TransformEvidenceViolation
from elspeth.contracts.evidence_budget import MAX_EVIDENCE_BYTES, checked_evidence_json
from elspeth.contracts.evidence_history import PaginationHistory, RejectionHistory
from elspeth.contracts.generation import MalformedGenerationError
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.malformed_response import MalformedResponseReason
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT
from elspeth.plugins.infrastructure.clients.fingerprinting import Retained, assess_links
from elspeth.plugins.transforms.web_scrape_pagination import PageProvenance, PaginationConfig


def _page(number: int = 1, *, follow: bool = False) -> dict[str, Any]:
    return PageProvenance(
        number=number,
        request_url=f"https://example.test/{number}",
        final_url=f"https://example.test/{number}",
        request_ref=f"request-{number}",
        response_ref=f"response-{number}",
        body_bytes=57,
        next_source="link_header",
        stop="followed" if follow else "no_next",
        selected_next_url=f"https://example.test/{number + 1}" if follow else None,
        link_evidence=(Retained("</Ω>; rel=next"),) if follow else (MalformedResponseReason.CONTENT_INVALID,),
    ).to_audit()


def _increment(base: dict[str, Any], **members: object) -> int:
    return len(canonical_json({**base, **members}).encode()) - len(canonical_json(base).encode())


def test_history_preserves_all_links_and_exact_nested_or_direct_charge() -> None:
    config = PaginationConfig(mode="next_link_css", next_link_selector=".next", max_pages=18)
    pages = [_page(i, follow=i < config.max_pages) for i in range(1, config.max_pages + 1)]
    assessment = assess_links(",".join([f"</{'x' * 82}>; rel=next"] * 682))
    assert len(assessment.evidence) == 682 and all(type(entry) is Retained for entry in assessment.evidence)
    for page in pages:
        page["next_source"] = config.mode
    for page in pages[:-1]:
        page["link_evidence"] = [{"value": entry.value} for entry in assessment.evidence if isinstance(entry, Retained)]
    with pytest.raises(TransformEvidenceViolation):
        checked_evidence_json({"response": {"pagination_pages": pages}})
    history = PaginationHistory(pages, max_pages=config.max_pages)
    assert len(history.array_json.encode()) > MAX_EVIDENCE_BYTES
    assert history.array_json == canonical_json(pages)
    assert history.additional_bytes == _increment({"other": 1}, pagination_pages=pages)
    assert history.response_bytes == _increment({"reason": "api_error"}, response={"pagination_pages": pages})
    pages[0]["link_evidence"].pop()
    assert len(json.loads(history.array_json)[0]["link_evidence"]) == 682


def test_failed_next_fetch_and_over_budget_last_body_preserve_delivered_pages() -> None:
    config = PaginationConfig(mode="link_header", max_pages=2, max_total_body_bytes=1)
    for page in (_page(follow=True), _page()):
        assert PaginationHistory([page], max_pages=config.max_pages).array_json == canonical_json([page])


@pytest.mark.parametrize(
    ("pages", "limit"),
    [
        ([], 1),
        ([_page()], True),
        ([_page()], 101),
        ([_page(follow=True), _page(2)], 1),
        ([_page(2)], 2),
        ([_page(), _page(2)], 2),
        ([_page(follow=True)], 1),
        ([_page(follow=True), _page(2) | {"next_source": "next_link_css"}], 2),
        ([_page() | {"request_ref": ""}], 1),
        ([_page() | {"response_ref": "a" * 257}], 1),
        ([_page() | {"response_ref": "Authorization: Bearer private-example"}], 1),
        ([_page() | {"link_evidence": [{"value": "x" * 4096}] * 16}], 1),
        ([_page() | {"link_evidence": [{"reason": "unknown"}]}], 1),
        ([_page() | {"body_bytes": 2**53}], 1),
        ([_page() | {"unexpected": "private-example"}], 1),
    ],
)
def test_invalid_page_evidence_refused(pages: Any, limit: int) -> None:
    with pytest.raises(TransformEvidenceViolation) as caught:
        PaginationHistory(pages, max_pages=limit)
    _value_free(caught.value)


def _value_free(error: TransformEvidenceViolation) -> None:
    assert error.__context__ is error.__cause__ is None
    assert "private-example" not in canonical_json(error.to_audit_dict())


def test_rejection_groups_preserve_all_attempts_in_order_without_global_attempt_cap() -> None:
    groups = [
        [MalformedGenerationError("json_parse_failed", call_id=f"call_{query}_{i}").rejection() for i in range(171)] for query in range(3)
    ]
    groups.insert(1, [])
    expected = [entry for group in groups for entry in group]
    history = RejectionHistory(groups, max_attempts=172)
    assert history.array_json == canonical_json(expected)
    assert history.additional_bytes == _increment({"reason": "json_parse_failed"}, rejected_attempts=expected)
    assert history.additional_bytes == _increment({"queries_completed": 4}, rejected_attempts=expected)
    groups[0][0]["reason"] = "empty_completion"
    assert json.loads(history.array_json)[0]["reason"] == "json_parse_failed"


def test_single_retry_scope_accepts_context_tuple_and_refuses_overfull_query_with_spare_capacity_elsewhere() -> None:
    attempts = tuple(MalformedGenerationError("empty_completion", call_id=f"call_{i}").rejection() for i in range(2))
    assert RejectionHistory((attempts,), max_attempts=2).array_json == canonical_json(attempts)
    with pytest.raises(TransformEvidenceViolation):
        RejectionHistory((attempts, ()), max_attempts=1)


@pytest.mark.parametrize(
    "attempt",
    [
        {"call_id": "", "reason": "empty_completion"},
        {"call_id": "a" * 65, "reason": "empty_completion"},
        {"call_id": "Authorization: Bearer private-example", "reason": "empty_completion"},
        {"call_id": "call_1", "reason": "unrecorded"},
        {"call_id": "call_1", "reason": "empty_completion", "data": 1},
    ],
)
def test_rejection_requires_exact_semantic_call(attempt: Any) -> None:
    with pytest.raises(TransformEvidenceViolation) as caught:
        RejectionHistory([[attempt]], max_attempts=1)
    _value_free(caught.value)


def test_rejection_requires_real_attempt_scope_and_distinct_calls() -> None:
    attempt = MalformedGenerationError("empty_completion", call_id="call_1").rejection()
    for groups, limit in (([[attempt], [attempt]], 2), ([[attempt]], True), ([[attempt]], 0), ([[]], 1), ([], 1)):
        with pytest.raises(TransformEvidenceViolation):
            RejectionHistory(groups, max_attempts=limit)


def test_credential_policy_keeps_link_position_and_refuses_unclassified_text(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _page()
    page["link_evidence"] = [{"value": "Authorization: Bearer private-example"}, {"value": "other"}]
    result = PaginationHistory([page], max_pages=1)
    assert json.loads(result.array_json)[0]["link_evidence"] == [{"value": REDACTED_SECRET_TEXT}, {"value": "other"}]

    original = credential_material._classify_string

    def fail_on_link(value: str, *, purpose: credential_material.CredentialScanPurpose) -> str | None:
        if value == "other":
            raise ValueError("private-example")
        return original(value, purpose=purpose)

    monkeypatch.setattr(credential_material, "_classify_string", fail_on_link)
    try:
        raise ValueError("private-example")
    except ValueError:
        with pytest.raises(TransformEvidenceViolation) as caught:
            PaginationHistory([page], max_pages=1)
        _value_free(caught.value)
