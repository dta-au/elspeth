"""An output records only what the refusal and the affected fields establish."""

from __future__ import annotations

import pytest
from pydantic import ConfigDict, JsonValue, ValidationError

from elspeth.contracts import PluginSchema, TokenInfo
from elspeth.contracts.diversion import OutputRefusalKind, RowDiversion
from elspeth.contracts.errors import AuditIntegrityError, DeclaredOutputTypeViolation
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
from elspeth.contracts.transform_failures import RowFailure
from elspeth.engine.executors.declared_output_types import verify_produced_output_types
from elspeth.engine.executors.sink_refusal import refusal_context, schema_refusal, verify_recorded_refusal
from elspeth.plugins.infrastructure.manager import PluginManager


def test_matching_hash_cannot_reconcile_two_different_specific_kinds() -> None:
    context: dict[str, JsonValue] = {"diversion_reason_hash": "digest", "diversion_kind": "output_encoding_failed"}
    verify_recorded_refusal({"context": context}, "digest", OutputRefusalKind.REJECTED)
    verify_recorded_refusal({"context": context}, "digest", OutputRefusalKind.ENCODING)
    with pytest.raises(AuditIntegrityError, match="recorded reason disagrees"):
        verify_recorded_refusal({"context": context}, "digest", OutputRefusalKind.SCHEMA)


class _Numbers(PluginSchema):
    model_config = ConfigDict(strict=True, extra="forbid")
    first: int
    second: int
    nested: dict[str, int]


def test_only_output_kinds_are_shared_with_completion() -> None:
    assert {kind.value for kind in OutputRefusalKind} == {reason.value for reason in RowFailure if reason.name.startswith("OUTPUT_")}
    assert RowDiversion(0, "Constraint violation: invented", {}).kind is OutputRefusalKind.REJECTED


@pytest.mark.parametrize(
    ("row", "kind", "fields"),
    [
        ({"second": "private", "nested": {"private-key": "private"}}, OutputRefusalKind.WRONG_TYPE, ("nested", "second")),
        ({"first": 1, "nested": {}, "private-header": 2}, OutputRefusalKind.MISSING_FIELD, ()),
        ({"first": 1, "second": 2, "nested": {}, "private-header": 3}, OutputRefusalKind.SCHEMA, ()),
    ],
)
def test_schema_priority_and_declared_names_only(row: dict[str, object], kind: OutputRefusalKind, fields: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError) as caught:
        _Numbers.model_validate(row)
    assert schema_refusal(caught.value, _Numbers) == (kind, fields)


class _TypedExtras(PluginSchema):
    model_config = ConfigDict(strict=True, extra="allow")
    __pydantic_extra__: dict[str, int]
    first: int


def test_a_name_that_only_the_row_brings_is_no_affected_field() -> None:
    with pytest.raises(ValidationError) as caught:
        _TypedExtras.model_validate({"first": "private", "private-header": "private"})
    assert {error["loc"] for error in caught.value.errors()} == {("first",), ("private-header",)}
    assert schema_refusal(caught.value, _TypedExtras) == (OutputRefusalKind.WRONG_TYPE, ("first",))


@pytest.mark.parametrize("declarer", ["operator", "plugin"])
def test_a_broken_promise_is_attributed_at_the_transform(declarer: str) -> None:
    """ADR-050 can identify the declarer before the row reaches the output."""
    schema = {"mode": "flexible", "fields": ["first: int"]} if declarer == "operator" else {"mode": "observed"}
    manager = PluginManager()
    manager.register_builtin_plugins()
    transform = manager.create_transform("type_coerce", {"schema": schema, "conversions": [{"field": "first", "to": "int"}]})
    original = SchemaContract("FLEXIBLE", (FieldContract.inferred("first", "Private Header", 3),), locked=True)
    contract = SchemaContract("FLEXIBLE", (transform.output_field_declarations()["first"].contract,), locked=True)
    broken = PipelineRow({"first": "private"}, contract)
    with pytest.raises(DeclaredOutputTypeViolation) as caught:
        verify_produced_output_types(transform=transform, input_row=PipelineRow({"first": 3}, original), emitted_rows=[broken])
    reason = caught.value.to_transform_error_reason()
    assert (reason["field"], reason["expected"], reason["actual"], reason["declared_by"]) == ("first", "int", "str", declarer)

    # Exercise the output boundary independently with that same malformed row.
    with pytest.raises(ValidationError) as refused:
        _Numbers.model_validate(broken.to_dict())
    kind, fields = schema_refusal(refused.value, _Numbers)
    context = refusal_context(TokenInfo("row", "token", broken), "digest", kind, fields)
    assert context["type_errors"] == [{"field": "first", "declared_by": "upstream"}]


def test_only_a_concrete_declaration_is_an_upstream_promise() -> None:
    contract = SchemaContract(
        mode="FLEXIBLE",
        fields=(
            FieldContract("count", "Private Header", int, True, "declared"),
            FieldContract("open", "open", object, True, "declared"),
            FieldContract.inferred("observed", "observed", 3),
            FieldContract("untouched", "untouched", int, True, "declared"),
        ),
        locked=True,
    )
    row = PipelineRow({"count": "private", "open": "private", "observed": "private", "unknown": "private", "untouched": 2}, contract)
    token = TokenInfo("row", "token", row)
    context = refusal_context(token, "digest", OutputRefusalKind.WRONG_TYPE, ("count", "open", "observed", "unknown"))
    assert context["type_errors"] == [
        {"field": "count", "declared_by": "upstream"},
        {"field": "open", "declared_by": None},
        {"field": "observed", "declared_by": None},
        {"field": "unknown", "declared_by": None},
    ]
    assert "private" not in str(context).lower()
    assert "type_errors" not in refusal_context(token, "digest", OutputRefusalKind.ENCODING, ())
