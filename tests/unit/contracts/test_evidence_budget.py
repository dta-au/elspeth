"""The ordinary verdict and its context each get one lossless, scrubbed JSON budget."""

from __future__ import annotations

import json
from typing import Any

import pytest

from elspeth.contracts import credential_material
from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY as POLICY
from elspeth.contracts.errors import TIER_1_ERRORS, TransformEvidenceViolation
from elspeth.contracts.evidence_budget import MAX_EVIDENCE_BYTES, checked_evidence_json
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT, scrub_payload_for_audit

_CREDENTIAL = "Authorization: Bearer private-example"


def _refused(value: object) -> None:
    with pytest.raises(TransformEvidenceViolation) as caught:
        checked_evidence_json(value)
    error = caught.value
    assert isinstance(error, TIER_1_ERRORS)
    assert error.__context__ is error.__cause__ is None
    assert str(error) == "Invalid or over-budget ordinary evidence"
    assert "private-example" not in canonical_json(error.to_audit_dict())


def test_canonical_detached_result_matches_the_audit_scrubber() -> None:
    values = [None, True, 2**53 - 1, -1.25, -0.0, "Ω", _CREDENTIAL]
    record = {"nested": (values, values), "password": {"hidden": 1}, _CREDENTIAL: "plain"}
    expected = canonical_json(scrub_payload_for_audit(record))
    text = checked_evidence_json(record)
    assert text == expected and "private-example" not in text
    assert json.loads(text)["password"] == REDACTED_SECRET_TEXT
    assert values[-1] == _CREDENTIAL
    values.clear()
    assert text == expected


@pytest.mark.parametrize("role", ["reason", "action", "context"])
def test_complete_object_bytes_are_charged_after_redaction(role: str) -> None:
    assert MAX_EVIDENCE_BYTES == 1024**2
    # Count the nested object, multibyte key, escaped controls and a shortened secret.
    payload = ["\x00" * 40000] * 4
    record = {role: "test", "Ω\n": {"password": "x" * 100000, "details": payload}}
    remaining = MAX_EVIDENCE_BYTES - len(canonical_json(scrub_payload_for_audit(record)).encode())
    payload.append("y" * (remaining - 3))  # comma and quotes
    assert len(canonical_json(record).encode()) > MAX_EVIDENCE_BYTES
    text = checked_evidence_json(record)
    assert len(text.encode()) == MAX_EVIDENCE_BYTES
    assert text == canonical_json(scrub_payload_for_audit(record))
    payload[-1] += "z"
    _refused(record)


def test_redaction_can_make_a_record_too_large() -> None:
    record = {"password": "", "details": ["\x00" * 40000] * 4}
    details = record["details"]
    assert isinstance(details, list)
    details.append("a" * (MAX_EVIDENCE_BYTES - len(canonical_json(record).encode()) - 3))
    assert len(canonical_json(record).encode()) == MAX_EVIDENCE_BYTES
    _refused(record)


@pytest.mark.parametrize("as_key", [True, False])
def test_detector_string_limit_uses_utf8_bytes(as_key: bool) -> None:
    text = "😀" * (POLICY.max_string_bytes // 4)
    exact = {text: 1} if as_key else {"note": text}
    assert checked_evidence_json(exact) == canonical_json(exact)
    _refused({text + "x": 1} if as_key else {"note": text + "x"})


@pytest.mark.parametrize("key", ["validation_warnings", "quarantined_indices", "pagination_pages", "rejected_attempts", "fields_added"])
def test_a_key_never_grants_a_structural_exception(key: str) -> None:
    exact = {key: [0] * POLICY.max_width}
    assert checked_evidence_json(exact) == canonical_json(exact)
    _refused({key: [0] * (POLICY.max_width + 1)})


def test_mapping_width_depth_and_shared_children() -> None:
    wide = {str(i): i for i in range(POLICY.max_width)}
    assert checked_evidence_json(wide) == canonical_json(wide)
    _refused({**wide, "extra": 0})
    deep: dict[str, Any] = {"leaf": 1}
    for _ in range(POLICY.max_depth - 1):
        deep = {"more": deep}
    assert checked_evidence_json(deep) == canonical_json(deep)
    _refused({"too": deep})
    shared = [0] * 511
    tree = {"a": [shared] * 7 + [[1] * 509]}  # root, array, 8 arrays, 4086 leaves
    assert checked_evidence_json(tree) == canonical_json(tree)
    tree["a"][-1].append(2)
    _refused(tree)


@pytest.mark.parametrize("second", [REDACTED_SECRET_TEXT, _CREDENTIAL + "-other"])
def test_refuses_nested_key_collision(second: str) -> None:
    _refused({"nested": [{_CREDENTIAL: 1, second: 1}]})


@pytest.mark.parametrize("v", [2**53, -(2**53), float("inf"), float("nan"), "private-example\ud800", object(), {1}, b"bytes"])
def test_bad_leaf_even_beneath_secret_field(v: object) -> None:
    _refused({"field": v})
    _refused({"password": [v]})


def test_malformed_mapping_and_cycle() -> None:
    _refused([])
    _refused({1: "value"})
    _refused({"private-example\ud800": "value"})
    cyclic: dict[str, Any] = {}
    cyclic["child"] = cyclic
    _refused(cyclic)


def test_refusal_drops_an_active_exception_during_error_conversion() -> None:
    try:
        raise RuntimeError("private-example")
    except RuntimeError:
        _refused({"wrong": float("nan")})


def test_unsupported_values_are_never_interrogated() -> None:
    calls = []

    class External:
        def __repr__(self) -> str:
            calls.append("repr")
            return "private-example"

        def __eq__(self, other: object) -> bool:
            calls.append("eq")
            return False

    _refused({"data": External()})
    assert not calls


def test_a_scrub_failure_is_not_a_successful_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("private-example")

    monkeypatch.setattr(credential_material, "_classify_string", fail)
    _refused({"safe": "text"})
