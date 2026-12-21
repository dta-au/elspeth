"""A complete field list is bound to one operation and one ordered result."""

from __future__ import annotations

import json
from typing import Any

import pytest

from elspeth.contracts.errors import TransformErrorReason, TransformEvidenceViolation
from elspeth.contracts.evidence_budget import MAX_EVIDENCE_BYTES, checked_evidence_json
from elspeth.contracts.evidence_fields_complete import CompleteFields
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.pending_decision import PendingDecisionKind
from elspeth.contracts.results import TransformResult
from elspeth.contracts.types import NodeID
from elspeth.core.landscape.data_flow.serialization import record_transform_reason
from elspeth.engine.executors.transform import record_transform_error_with_routing
from tests.fixtures.executors import _make_factory, _make_token, _make_transform
from tests.fixtures.factories import make_context


def _missing() -> CompleteFields:
    proof = CompleteFields.missing(declared=("z", "exists", "a"), available=frozenset({"other", "exists"}))
    assert proof is not None and proof.names == ("z", "a")
    return proof


def test_declared_proofs_bind_order_and_kind() -> None:
    missing = _missing()
    collisions = CompleteFields.collisions(declared=frozenset({"z", "a", "unused"}), available=frozenset({"z", "a", "other"}))
    assert collisions is not None and collisions.names == ("a", "z")
    assert CompleteFields.missing(declared=("a",), available=frozenset({"a"})) is None
    assert CompleteFields.collisions(declared=frozenset({"a"}), available=frozenset({"b"})) is None
    for category, proof in (("missing_field", missing), ("field_collision", collisions)):
        assert proof.key == "fields"
        assert proof.category == category
        assert proof.array_json == canonical_json(proof.names)
        assert proof.additional_bytes == len(b',"fields":') + len(proof.array_json.encode())


@pytest.mark.parametrize(
    "declared,available",
    [
        (["a"], frozenset()),
        (("a",), {"a"}),
        (("a", "a"), frozenset()),
        (("a",), frozenset({1})),
        ((1,), frozenset()),
        (("private-example\ud800",), frozenset()),
        (("Authorization: Bearer private-example",), frozenset()),
    ],
)
def test_bad_declarations_or_unscannable_names_are_refused(declared: Any, available: Any) -> None:
    with pytest.raises(TransformEvidenceViolation) as caught:
        CompleteFields.missing(declared=declared, available=available)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "private-example" not in str(caught.value)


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
    proof = _missing()
    with pytest.raises(TransformEvidenceViolation) as caught:
        TransformResult.error(reason, complete_fields=proof)
    assert "private-example" not in str(caught.value)


def test_error_cannot_reuse_a_success_proof_or_wrong_carrier() -> None:
    success = CompleteFields("fields_added", ["a"], expected=("a",), authority=frozenset({"a"}))
    candidates: tuple[Any, ...] = (success, object())
    for bad in candidates:
        with pytest.raises(TransformEvidenceViolation):
            TransformResult.error({"reason": "missing_field", "fields": ["a"]}, complete_fields=bad)
    with pytest.raises(TransformEvidenceViolation):
        TransformResult(status="success", row=None, rows=(), reason=None, success_reason={"action": "filtered"}, complete_fields=_missing())


def test_success_proof_constructor_does_not_admit_an_error_field_key() -> None:
    key: Any = "fields"
    with pytest.raises(TransformEvidenceViolation):
        CompleteFields(key, ["a"], expected=("a",), authority=frozenset({"a"}))


def test_collision_proof_rejects_an_invalid_declaration_and_a_missing_field_reason() -> None:
    bad: Any = frozenset({"a", 42})
    with pytest.raises(TransformEvidenceViolation):
        CompleteFields.collisions(declared=bad, available=frozenset({"a"}))
    proof = CompleteFields.collisions(declared=frozenset({"a", "b"}), available=frozenset({"a"}))
    with pytest.raises(TransformEvidenceViolation):
        record_transform_reason({"reason": "missing_field", "fields": ["a"]}, complete_fields=proof)


@pytest.mark.parametrize("change", ["order", "category", "extra", "type"])
def test_late_edit_refused_before_either_verdict_write(change: str) -> None:
    proof = _missing()
    reason: TransformErrorReason = {"reason": "missing_field", "fields": list(proof.names)}
    result = TransformResult.error(reason, complete_fields=proof)
    assert result.complete_fields is proof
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
def test_ordinary_and_bound_fields_use_independent_limits(size: int) -> None:
    names = tuple(f"column_{i}" for i in reversed(range(size)))
    reason: TransformErrorReason = {"reason": "missing_field", "fields": list(names)}
    ordinary = json.loads(record_transform_reason(reason).text)
    if size > 512:
        assert ordinary["fields"] == {"__evidence_redacted__": "width", "path": "/fields"}
    else:
        assert ordinary == reason
    proof = CompleteFields.missing(declared=names, available=frozenset())
    assert proof is not None
    assert record_transform_reason(reason, complete_fields=proof).text == canonical_json(reason)


def test_exact_ordinary_budget_plus_escaped_complete_increment() -> None:
    names = tuple(f'column_{i}_Ω"'.ljust(2100, "x") for i in range(513))
    proof = CompleteFields.missing(declared=names, available=frozenset())
    assert proof is not None and proof.additional_bytes > MAX_EVIDENCE_BYTES
    padding = ["\x00" * 40000] * 4
    reason: TransformErrorReason = {"reason": "missing_field", "response": {"password": "private-example", "more": padding}}
    remaining = MAX_EVIDENCE_BYTES - len(checked_evidence_json(reason).encode())
    padding.append("x" * (remaining - 3))
    assert len(checked_evidence_json(reason).encode()) == MAX_EVIDENCE_BYTES
    reason["fields"] = list(names)
    text = record_transform_reason(reason, complete_fields=proof).text
    assert len(text.encode()) == MAX_EVIDENCE_BYTES + proof.additional_bytes
    assert json.loads(text)["fields"] == list(names)
    assert "private-example" not in text
    padding[-1] += "x"
    with pytest.raises(TransformEvidenceViolation):
        record_transform_reason(reason, complete_fields=proof)


@pytest.mark.parametrize("sibling", [{"fields": [0] * 513}, {"__evidence_redacted__": "width", "path": "/response"}, {"x": float("nan")}])
def test_complete_proof_cannot_exempt_a_sibling(sibling: dict[str, Any]) -> None:
    reason: TransformErrorReason = {"reason": "missing_field", "fields": ["z", "a"], "response": sibling}
    with pytest.raises(TransformEvidenceViolation):
        record_transform_reason(reason, complete_fields=_missing())
