"""Error evidence has one ordinary limit; proven field lists and histories stay complete beside it."""

from __future__ import annotations

import json
from typing import Any

import pytest

from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY
from elspeth.contracts.errors import TransformErrorReason, TransformEvidenceViolation
from elspeth.contracts.evidence_excerpt import MAX_EVIDENCE_BYTES
from elspeth.contracts.evidence_fields_complete import CompleteFields
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.pending_decision import PendingDecisionKind
from elspeth.contracts.recorded_error import envelope_diagnostic, read_transform_verdict
from elspeth.contracts.results import TransformResult
from elspeth.contracts.types import NodeID
from elspeth.core.landscape.data_flow.serialization import record_transform_reason
from elspeth.engine.executors.transform import record_transform_error_with_routing
from tests.fixtures.executors import _make_factory, _make_token, _make_transform
from tests.fixtures.factories import make_context

_MAX_STRING = DEFAULT_CREDENTIAL_TRAVERSAL_POLICY.max_string_bytes


def _missing() -> CompleteFields:
    proof = CompleteFields.missing(declared=("z", "exists", "a"), available=frozenset({"other", "exists"}))
    assert proof is not None and proof.names == ("z", "a")
    return proof


def test_missing_keeps_declared_order_and_collisions_are_sorted() -> None:
    assert _missing().category == "missing_field"
    collisions = CompleteFields.collisions(declared=frozenset({"z", "a", "unused"}), available=frozenset({"z", "a", "other"}))
    assert collisions is not None and (collisions.category, collisions.names) == ("field_collision", ("a", "z"))
    assert CompleteFields.missing(declared=("a",), available=frozenset({"a"})) is None
    assert CompleteFields.collisions(declared=frozenset({"a"}), available=frozenset({"b"})) is None


@pytest.mark.parametrize(
    "names,category",
    [
        (["a", "z"], "missing_field"),
        (["z"], "missing_field"),
        (["z", "a", "private-example"], "missing_field"),
        (["z", "z"], "missing_field"),
        (("z", "a"), "missing_field"),
        (["z", "a"], "field_collision"),
        (["z", "a"], "private-example"),
        (None, "missing_field"),
    ],
)
def test_wrong_order_category_or_member_rejected_at_construction(names: Any, category: Any) -> None:
    reason: TransformErrorReason = {"reason": category}
    if names is not None:
        reason["fields"] = names
    with pytest.raises(TransformEvidenceViolation) as caught:
        TransformResult.error(reason, complete_fields=_missing())
    assert "private-example" not in str(caught.value)


def test_success_and_foreign_carriers_are_refused() -> None:
    foreign: Any = object()
    with pytest.raises(TransformEvidenceViolation):
        TransformResult.error({"reason": "missing_field", "fields": ["a"]}, complete_fields=foreign)
    with pytest.raises(TransformEvidenceViolation):
        TransformResult(status="success", row=None, rows=(), reason=None, success_reason={"action": "filtered"}, complete_fields=_missing())


@pytest.mark.parametrize("change", ["order", "category", "extra", "type"])
def test_late_edit_refused_before_either_verdict_write(change: str) -> None:
    proof = _missing()
    reason: TransformErrorReason = {"reason": "missing_field", "fields": list(proof.names)}
    result = TransformResult.error(reason, complete_fields=proof)
    if change == "order":
        reason["fields"].reverse()
    elif change == "category":
        reason["reason"] = "field_collision"
    elif change == "extra":
        reason["fields"].append("private-example")
    else:

        class Impostor(str):
            def __eq__(self, other: object) -> bool:
                raise AssertionError("untrusted comparison")

        reason["fields"][0] = Impostor("z")
    factory = _make_factory()
    token = _make_token()
    ctx = make_context(token=token)
    ctx.landscape = factory.execution
    with pytest.raises(TransformEvidenceViolation) as caught:
        record_transform_error_with_routing(
            decision_kind=PendingDecisionKind.TRANSFORM_ERROR,
            ctx=ctx,
            execution=factory.execution,
            error_edge_ids={NodeID("node_1"): "edge-err-1"},
            state_id="state-1",
            token=token,
            transform=_make_transform(on_error="error_sink"),
            row={"field": "value"},
            error_details=reason,
            on_error="error_sink",
            complete_fields=result.complete_fields,
        )
    assert "private-example" not in str(caught.value)
    factory.execution.record_transform_error.assert_not_called()
    factory.execution.record_routing_event.assert_not_called()


@pytest.mark.parametrize("size", [512, 513, 4097])
def test_only_a_proven_list_is_kept_past_the_width_limit(size: int) -> None:
    names = tuple(f"column_{i}" for i in reversed(range(size)))
    reason: TransformErrorReason = {"reason": "missing_field", "fields": list(names)}
    ordinary = json.loads(record_transform_reason(reason).text)
    if size > 512:
        assert ordinary["fields"] == {"__evidence_redacted__": "width", "path": "/fields"}
    else:
        assert ordinary == reason
    proof = CompleteFields.missing(declared=names, available=frozenset())
    assert record_transform_reason(reason, complete_fields=proof).text == canonical_json(reason)


@pytest.mark.parametrize("name", ["Authorization: Bearer private-example-of-a-token", "private-example\ud800", "x" * (_MAX_STRING + 1)])
def test_a_name_that_cannot_be_stored_as_itself_never_ends_the_run(name: str) -> None:
    proof = CompleteFields.missing(declared=(name,), available=frozenset())
    assert proof is not None
    text = record_transform_reason({"reason": "missing_field", "fields": [name]}, complete_fields=proof).text
    assert read_transform_verdict(text)["reason"] == "missing_field"
    assert "private-example" not in text and len(text) < 1000


def _withheld(key: str) -> dict[str, str]:
    return {"__evidence_redacted__": "budget", "path": f"/{key}"}


def _filled(target: int, unit: str) -> TransformErrorReason:
    """A reason whose canonical text is exactly ``target`` bytes, in strings under the per-string limit."""
    parts = [unit * (200_000 // len(unit.encode())) for _ in range(5)]
    parts.append("")
    reason: TransformErrorReason = {"reason": "missing_field", "response": {"parts": parts}}
    parts[-1] = "x" * (target - len(canonical_json(reason).encode()))
    assert len(canonical_json(reason).encode()) == target
    return reason


@pytest.mark.parametrize("unit", ["a", "Ω", "漢"])
def test_ordinary_limit_is_inclusive_and_counts_encoded_bytes(unit: str) -> None:
    fits = _filled(MAX_EVIDENCE_BYTES, unit)
    assert record_transform_reason(fits).text == canonical_json(fits)

    over = read_transform_verdict(record_transform_reason(_filled(MAX_EVIDENCE_BYTES + 1, unit)).text)
    assert over == {"reason": "missing_field", "response": _withheld("response")}


def test_many_small_items_count_together() -> None:
    small = [{"text": "Ω" * 200} for _ in range(500)]
    reason: TransformErrorReason = {"reason": "missing_field", "response": {str(i): small for i in range(3)}}
    assert record_transform_reason(reason).text == canonical_json(reason)
    wide = [{"text": "Ω" * 500} for _ in range(500)]
    assert len(canonical_json(wide).encode()) < MAX_EVIDENCE_BYTES
    reason["response"] = {str(i): wide for i in range(3)}
    assert read_transform_verdict(record_transform_reason(reason).text) == {"reason": "missing_field", "response": _withheld("response")}


@pytest.mark.parametrize("unit", ["a", "Ω"])
def test_one_oversized_string_is_marked_and_its_siblings_survive(unit: str) -> None:
    fits = unit * (_MAX_STRING // len(unit.encode()))
    reason: TransformErrorReason = {"reason": "missing_field", "field": "kept", "error": fits}
    assert record_transform_reason(reason).text == canonical_json(reason)
    reason["error"] = fits + "x"
    recorded = read_transform_verdict(record_transform_reason(reason).text)
    assert recorded == {
        "reason": "missing_field",
        "field": "kept",
        "error": {"__evidence_redacted__": "budget", "path": "/error"},
    }


def test_complete_fields_are_added_beside_a_full_ordinary_diagnostic() -> None:
    names = tuple(f'column_{i}_Ω"'.ljust(2100, "x") for i in range(513))
    proof = CompleteFields.missing(declared=names, available=frozenset())
    assert len(canonical_json(names).encode()) > MAX_EVIDENCE_BYTES
    reason = _filled(MAX_EVIDENCE_BYTES, "a")
    reason["fields"] = list(names)
    text = record_transform_reason(reason, complete_fields=proof).text
    assert text == canonical_json(reason)
    assert read_transform_verdict(text)["fields"] == list(names)
    over = _filled(MAX_EVIDENCE_BYTES + 1, "a")
    over["fields"] = list(names)
    recorded = read_transform_verdict(record_transform_reason(over, complete_fields=proof).text)
    assert recorded == {"reason": "missing_field", "fields": list(names), "response": _withheld("response")}


def test_complete_histories_are_kept_beside_ordinary_evidence() -> None:
    attempts = [{"call_id": f"{i:036d}", "reason": "json_parse_failed"} for i in range(20_000)]
    reason: Any = {"reason": "llm_call_failed", "error": "final attempt", "rejected_attempts": attempts}
    text = record_transform_reason(reason).text
    assert len(text.encode()) > MAX_EVIDENCE_BYTES
    assert read_transform_verdict(text)["rejected_attempts"] == attempts
    # The key alone earns nothing: a record of any other shape is ordinary.
    reason["rejected_attempts"] = [{**entry, "note": "x"} for entry in attempts]
    assert json.loads(record_transform_reason(reason).text)["rejected_attempts"] == {
        "__evidence_redacted__": "width",
        "path": "/rejected_attempts",
    }


def test_a_proven_list_exempts_only_itself() -> None:
    reason: TransformErrorReason = {"reason": "missing_field", "fields": ["z", "a"], "response": {"fields": [0] * 513}}
    recorded = json.loads(record_transform_reason(reason, complete_fields=_missing()).text)
    assert recorded["fields"] == ["z", "a"]
    assert recorded["response"]["fields"] == {"__evidence_redacted__": "width", "path": "/response/fields"}


_ATTEMPTS = [{"call_id": f"{i:036d}", "reason": "json_parse_failed"} for i in range(10)]
_PAGE = {
    "number": 1,
    "request_url": "https://example.test/items",
    "final_url": "https://example.test/items",
    "request_ref": "a" * 64,
    "response_ref": "b" * 64,
    "body_bytes": 10,
    "next_source": "link_header",
    "selected_next_url": None,
    "stop": "no_next",
    "link_evidence": [],
}


@pytest.mark.parametrize(
    "errors",
    [
        ["x" * 2_700] * 400,  # bytes in total, each text far below its own limit
        ["\x01" * 200_000],  # one text below 256 KiB that JSON escaping makes six times longer
        [[1] * 500 for _ in range(9)],  # the node limit
    ],
    ids=["many_texts", "escaped_text", "nodes"],
)
@pytest.mark.parametrize("first", [True, False], ids=["errors_first", "errors_last"])
@pytest.mark.parametrize(
    "key,records", [("rejected_attempts", _ATTEMPTS), ("response", {"pagination_pages": [_PAGE]})], ids=["attempts", "pages"]
)
def test_only_the_oversized_ordinary_value_is_withheld(errors: Any, first: bool, key: str, records: Any) -> None:
    kept = {"error": "final attempt", "field": "value", key: records}
    reason: Any = {"reason": "llm_call_failed", **({"errors": errors, **kept} if first else {**kept, "errors": errors})}
    text = record_transform_reason(reason).text
    assert read_transform_verdict(text) == {"reason": "llm_call_failed", **kept, "errors": _withheld("errors")}
    assert len(text) < 2_000


def test_as_many_ordinary_values_are_withheld_as_the_limit_needs() -> None:
    sizes = {"error": 100_000, "message": 250_000, "expected": 240_000, "actual": 230_000, "cause": 220_000, "value": 210_000}
    reason: Any = {"reason": "api_error", **{key: "x" * size for key, size in sizes.items()}}
    recorded = read_transform_verdict(record_transform_reason(reason).text)
    assert recorded == {**reason, "message": _withheld("message")}


def test_the_record_is_an_envelope_when_the_key_names_alone_pass_the_limit() -> None:
    reason: Any = {"reason": "api_error", **{f"{i}_".ljust(200_000, "x"): 1 for i in range(6)}}
    verdict = read_transform_verdict(record_transform_reason(reason).text)
    assert envelope_diagnostic(verdict) == "EvidenceBudgetExceeded: detail withheld"
