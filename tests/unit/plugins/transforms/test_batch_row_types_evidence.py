"""Batch reason construction never changes the supplied evidence of membership."""

from decimal import Decimal
from types import MappingProxyType

import pytest

from elspeth.contracts.hashing import canonical_json
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT, scrub_transform_error_reason
from elspeth.plugins.transforms._batch_row_types import (
    BatchRowFieldCollisionError,
    BatchRowTypeError,
    attach_row_errors,
    batch_key_error,
    require_scalar_group_key,
)


@pytest.mark.parametrize("found", ["unexpected", "\ud800", "a" * 500])
def test_wrong_type_keeps_no_arbitrary_type_name(found: str) -> None:
    error = BatchRowTypeError(field="a\ud800", expected="numeric (int or float)", found=found, row_index=7)
    reason = error.as_reason()
    assert reason == {
        "reason": "invalid_input",
        "error_type": "wrong_type",
        "field": "<invalid-field>",
        "expected": "numeric (int or float)",
        "actual_type": "other",
        "error": "must be numeric (int or float), got other in row 7",
    }
    assert found not in str(error)
    canonical_json(reason)


def test_scalar_rejection_never_calls_an_external_metaclass() -> None:
    class Meta(type):
        def __eq__(self, other):
            raise AssertionError

        def __getattribute__(self, name):
            raise AssertionError

    class External(metaclass=Meta):
        pass

    with pytest.raises(BatchRowTypeError) as error:
        require_scalar_group_key(External(), field="group", row_index=1)
    assert error.value.as_reason()["actual_type"] == "other"


def test_group_key_and_rendered_type_contracts() -> None:
    require_scalar_group_key(Decimal("1"), field="group", row_index=1)
    with pytest.raises(BatchRowTypeError) as error:
        require_scalar_group_key(MappingProxyType({}), field="group", row_index=2)
    assert error.value.as_reason()["error"] == "must be a scalar group key, got mappingproxy in row 2"
    assert BatchRowTypeError(field="score", expected="int", found="Decimal", row_index=3).as_reason()["actual_type"] == "Decimal"


def test_collision_labels_are_diagnostic_only() -> None:
    fields = ["rank", "sk-" + "o" * 20 + "T3Bl" + "bkFJ" + "O" * 20, "x" * 201, "\ud800"]
    error = BatchRowFieldCollisionError(row_index=4, collisions=fields.copy())
    reason = error.as_reason()
    assert error.collisions == fields
    assert reason["collisions"] == ["rank", REDACTED_SECRET_TEXT, "<invalid-field>", "<invalid-field>"]
    assert "o" * 24 not in str(error) and "o" * 24 not in canonical_json(reason)
    assert "collisions_omitted" not in reason
    assert scrub_transform_error_reason(reason) == reason


def test_complete_collision_identity_is_independent_of_sample() -> None:
    fields = [f"rank_{i}" for i in range(515)]
    error = BatchRowFieldCollisionError(row_index=5, collisions=fields.copy())
    reason = error.as_reason()
    assert error.collisions == fields
    assert reason["collisions"] == fields[:512]
    assert reason["collisions_omitted"] == 3
    assert "515" in reason["error"] and "row 5" in reason["error"]
    assert scrub_transform_error_reason(reason) == reason


def test_single_collision_reason_unchanged() -> None:
    assert BatchRowFieldCollisionError(row_index=6, collisions=["copy_index"]).as_reason() == {
        "reason": "field_collision",
        "collisions": ["copy_index"],
        "error": "would overwrite existing input fields ['copy_index'] in row 6",
    }


@pytest.mark.parametrize("length", [200, 201])
def test_collision_message_limit_keeps_full_structured_label(length: int) -> None:
    field = "x" * (length - len("would overwrite existing input fields [''] in row 6"))
    original = f"would overwrite existing input fields {[field]} in row 6"
    assert len(original) == length
    reason = BatchRowFieldCollisionError(row_index=6, collisions=[field]).as_reason()
    assert reason["collisions"] == [field]
    assert "collisions_omitted" not in reason
    assert reason["error"] == (original if length == 200 else "would overwrite 1 existing input field in row 6")


def test_key_error_checks_field_and_keeps_original_positions() -> None:
    result = batch_key_error(
        field="sk-" + "o" * 20 + "T3Bl" + "bkFJ" + "O" * 20,
        cause="non_finite_group_key",
        indices=[8],
    )
    assert result is not None and result.reason is not None
    assert result.reason["field"] == REDACTED_SECRET_TEXT
    assert result.reason["row_errors"] == [{"row_index": 8, "reason": "non_finite_group_key"}]


@pytest.mark.parametrize("index", [-1, True, 2**53])
def test_unrepresentable_internal_locations_are_refused(index: int) -> None:
    with pytest.raises(ValueError, match="row_index"):
        BatchRowTypeError(field="x", row_index=index, expected="int", found="str").as_reason()
    with pytest.raises(ValueError, match="row_index"):
        BatchRowFieldCollisionError(row_index=index, collisions=["existing"]).as_reason()
    with pytest.raises(ValueError, match="row_index"):
        attach_row_errors({"reason": "validation_failed"}, ("missing_label", [index]))


def test_row_error_samples_reject_unknown_cause() -> None:
    with pytest.raises(ValueError, match="cause"):
        attach_row_errors({"reason": "validation_failed"}, ("unexpected", [1]))
