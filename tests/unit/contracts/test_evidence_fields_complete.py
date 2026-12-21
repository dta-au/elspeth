"""Complete field-change evidence needs a separate ordered statement and an actual field authority."""

from __future__ import annotations

import json
from typing import Any

import pytest

from elspeth.contracts import credential_material
from elspeth.contracts.errors import TransformEvidenceViolation
from elspeth.contracts.evidence_budget import MAX_EVIDENCE_BYTES, checked_evidence_json
from elspeth.contracts.evidence_fields_complete import CompleteFields
from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
from elspeth.plugins.transforms.type_coerce import TypeCoerce
from elspeth.testing import make_row
from tests.fixtures.factories import make_context
from tests.unit.plugins.transforms import test_blob_csv_expand as csv


def _refused(names: object, *, expected: Any, authority: Any, key: Any = "fields_added") -> None:
    with pytest.raises(TransformEvidenceViolation) as caught:
        CompleteFields(key, names, expected=expected, authority=authority)
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert str(caught.value) == "Invalid complete field evidence"
    assert "private-example" not in canonical_json(caught.value.to_audit_dict())


@pytest.mark.parametrize("key", ["fields_added", "fields_modified", "fields_removed"])
@pytest.mark.parametrize("expected", [(), ("z", "password", "Ω", 'quote"', "line\nbreak", "a")])
def test_complete_sequence_is_detached_and_charged_as_one_member(key: Any, expected: tuple[str, ...]) -> None:
    names = list(expected)
    result = CompleteFields(key, names, expected=expected, authority=frozenset(expected))
    names.append("extra")
    assert result.key == key
    assert result.names == expected
    assert result.array_json == json.dumps(expected, ensure_ascii=False, separators=(",", ":"))
    ordinary = {"action": "test"}
    assert result.additional_bytes == len(canonical_json({**ordinary, key: expected}).encode()) - len(canonical_json(ordinary).encode())


def test_schema_and_observation_distinguish_optional_labels_and_header_aliases() -> None:
    schema = SchemaContract(
        mode="FLEXIBLE",
        fields=(
            FieldContract("price", "PRICE", int, required=True, source="declared"),
            FieldContract("count", "COUNT", int, required=False, source="declared"),
        ),
    )
    row = PipelineRow({"price": 1, "extra": 2}, schema)
    assert "PRICE" in row
    for authority in (schema, row):
        _refused(["PRICE"], expected=("PRICE",), authority=authority)
    assert CompleteFields("fields_removed", ["extra"], expected=("extra",), authority=row).names == ("extra",)
    _refused(["extra"], expected=("extra",), authority=schema)
    assert CompleteFields("fields_added", ["count"], expected=("count",), authority=schema).names == ("count",)
    _refused(["count"], expected=("count",), authority=row)


@pytest.mark.parametrize("candidate", [["a"], ["b", "a"], ["a", "a"], ["a", "b", "c"], ["a", None], ("a", "b"), "ab"])
def test_membership_does_not_prove_order_completeness_or_shape(candidate: object) -> None:
    _refused(candidate, expected=("a", "b"), authority=frozenset({"a", "b", "c"}))


def test_repeated_type_conversion_preserves_operation_order() -> None:
    transform = TypeCoerce(
        {
            "schema": {"mode": "observed"},
            "conversions": [{"field": "x", "to": "int"}, {"field": "x", "to": "float"}],
        }
    )
    row = make_row({"x": "7"})
    result = transform.process(row, make_context())
    assert result.status == "success" and result.success_reason is not None
    names = result.success_reason["fields_modified"]
    assert names == ["x", "x"]
    bound = CompleteFields("fields_modified", names, expected=("x", "x"), authority=row)
    assert bound.names == ("x", "x")
    _refused(names, expected=("x",), authority=row)


def test_actual_csv_expansion_preserves_full_sorted_delta_above_ordinary_limit() -> None:
    headers = [f"field_{i:04d}_".ljust(2100, "x") for i in reversed(range(513))]
    body = (",".join(headers) + "\n" + ",".join(["1"] * len(headers)) + "\n").encode()
    ref = csv._hash(body)
    transform = csv._build_transform()
    transform._payload_store = csv._PayloadStoreFake({ref: body})
    row = make_row({"url": "https://example.test/a.csv", "blob_ref": ref})
    result = transform.process(row, make_context())
    assert result.rows is not None and result.success_reason is not None
    (output,) = result.rows
    names = result.success_reason["fields_added"]
    with pytest.raises(TransformEvidenceViolation):
        checked_evidence_json(result.success_reason)
    expected = tuple(sorted(set(output) - set(row)))
    assert len(expected) == 514
    bound = CompleteFields("fields_added", names, expected=expected, authority=output)
    assert bound.names == expected
    assert len(bound.array_json.encode()) > MAX_EVIDENCE_BYTES
    ordinary = {k: v for k, v in result.success_reason.items() if k != "fields_added"}
    assert len(checked_evidence_json(ordinary).encode()) + bound.additional_bytes == len(canonical_json(result.success_reason).encode())


def test_bad_authorities_and_non_field_keys_never_bind() -> None:
    _refused(["a"], expected=("a",), authority=frozenset({"b"}))
    _refused(["a"], expected=["a"], authority=frozenset({"a"}))
    _refused(["a"], expected=("a",), authority={"a": 1})
    _refused(["a"], expected=("a",), authority=frozenset({"a"}), key="validation_warnings")


@pytest.mark.parametrize("name", ["Authorization: Bearer private-example", "private-example\ud800", "x" * 262145])
def test_no_lossy_identifier_replacement(name: str) -> None:
    try:
        raise RuntimeError("private-example")
    except RuntimeError:
        _refused([name], expected=(name,), authority=frozenset({name}))


def test_unclassifiable_and_impostor_names_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class Foreign(str):
        def __eq__(self, other: object) -> bool:
            calls.append("foreign")
            return True

    _refused([Foreign("a")], expected=("a",), authority=frozenset({"a"}))
    _refused(["a"], expected=(Foreign("a"),), authority=frozenset({"a"}))
    assert not calls

    def broken_detector(*args: object, **kwargs: object) -> None:
        raise ValueError("private-example")

    monkeypatch.setattr(credential_material, "_classify_string", broken_detector)
    _refused(["a"], expected=("a",), authority=frozenset({"a"}))
