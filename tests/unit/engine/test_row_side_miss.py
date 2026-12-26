"""Whose fault a missing or an unnamed output field is, decided on real transforms (ADR-014)."""

from __future__ import annotations

from typing import Any

import pytest

from elspeth.contracts import TransformResult
from elspeth.contracts.errors import OrchestrationInvariantError, SchemaPromiseUnmetByRowViolation
from elspeth.contracts.schema import FieldDefinition
from elspeth.contracts.schema_contract import FieldContract, PipelineRow, SchemaContract
from elspeth.engine.executors.schema_config_mode import (
    row_side_miss,
    verify_schema_promises_of_batch,
    verify_schema_promises_of_row,
)
from elspeth.plugins.transforms.batch_replicate import BatchReplicate
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.plugins.transforms.value_transform import ValueTransform

_OBSERVED = {"mode": "observed", "guaranteed_fields": ["amount", "size"]}
_FIXED = {"mode": "fixed", "fields": ["id: int", "size: int?"]}


def _writes_x(schema: dict[str, Any]) -> ValueTransform:
    return ValueTransform({"schema": schema, "operations": [{"target": "x", "expression": "1"}]})


def _row(*names: str, mode: Any = "OBSERVED", locked: bool = True, inferred: tuple[str, ...] = (), kind: type = int) -> PipelineRow:
    fields = tuple(
        FieldContract(
            normalized_name=name,
            original_name=name,
            python_type=kind,
            required=name != "size",
            source="inferred" if name in inferred else "declared",
            nullable=name == "size",
        )
        for name in names
    )
    return PipelineRow(dict.fromkeys(names, 1), SchemaContract(mode=mode, fields=fields, locked=locked))


def _miss(plugin: Any, *emitted: PipelineRow, came: tuple[str, ...] = ("id",)) -> tuple[tuple[str, ...], int] | None:
    """The absent fields and the number of unnamed ones, or ``None`` when the fault is the step's."""
    miss = row_side_miss(plugin=plugin, emitted_rows=emitted, arrived=[frozenset(came)] * len(emitted))
    return None if miss is None else (miss.absent_fields, miss.unnamed_field_count)


def test_the_authors_promise_that_the_data_did_not_bring_is_the_rows() -> None:
    assert _miss(_writes_x(_OBSERVED), _row("id", "x")) == (("amount", "size"), 0)


def test_the_misses_of_several_rows_are_joined() -> None:
    miss = _miss(_writes_x(_OBSERVED), _row("id", "x", "size"), _row("id", "x", "amount"), _row("id", "x", "amount", "size"))
    assert miss == (("amount", "size"), 0)


def test_a_column_that_only_the_data_names_is_the_rows_and_is_counted() -> None:
    miss = _miss(PassThrough({"schema": _FIXED}), _row("id", "colour", mode="FIXED"), _row("id", "colour", "taste", mode="FIXED"))
    assert miss == ((), 2)


@pytest.mark.parametrize(
    "emitted, came",
    [
        ([_row("id", "x", "amount", "size")], ("id",)),
        ([_row("id", "x", "size")], ("id", "amount")),
        ([_row("id", "x")], ("id", "amount")),
        ([_row("id")], ("id",)),
        ([_row("id", "x"), _row("id")], ("id",)),
        ([_row("id", "x", mode="FLEXIBLE")], ("id",)),
        ([_row("id", "x", locked=False)], ("id",)),
        ([_row("id", "x"), _row("id", "x", locked=False)], ("id",)),
    ],
    ids=[
        "nothing is missing",
        "it arrived",
        "one of two arrived",
        "the step's own field is missing too",
        "the step's own field is missing in another row",
        "another mode",
        "not locked",
        "another row not locked",
    ],
)
def test_one_fault_of_the_code_makes_the_emission_the_codes(emitted: list[PipelineRow], came: tuple[str, ...]) -> None:
    assert _miss(_writes_x(_OBSERVED), *emitted, came=came) is None


@pytest.mark.parametrize(
    "emitted, came",
    [
        (_row("id", "colour", mode="FIXED", inferred=("colour",)), ("id",)),
        (_row("id", "colour", "taste", mode="FIXED", inferred=("taste",)), ("id",)),
        (_row("id", "colour", mode="FIXED"), ("id", "colour")),
        (_row("id", "colour", mode="FIXED", kind=str), ("id",)),
    ],
    ids=["not stamped", "one of two not stamped", "it arrived", "a declared field of another type"],
)
def test_a_field_too_many_that_the_step_made_is_the_codes(emitted: PipelineRow, came: tuple[str, ...]) -> None:
    assert _miss(PassThrough({"schema": _FIXED}), emitted, came=came) is None


def test_a_field_too_many_from_the_steps_own_table_is_the_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    step = PassThrough({"schema": _FIXED})
    monkeypatch.setattr(step, "created_output_fields", lambda: (FieldDefinition("colour", "int"),))
    assert _miss(step, _row("id", "colour", mode="FIXED")) is None


def test_a_promise_that_only_the_plugin_added_to_the_output_is_the_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    step = PassThrough({"schema": _OBSERVED})
    monkeypatch.setattr(step, "_schema_config", None)
    assert _miss(step, _row("id")) is None


def test_only_the_authors_names_count_as_the_authors_promise() -> None:
    assert _writes_x({"mode": "observed", "guaranteed_fields": ["amount", "x"]}).author_promised_output_fields() == {"amount"}
    assert PassThrough({"schema": {"mode": "flexible", "fields": ["id: int", "size: int?"]}}).author_promised_output_fields() == {"id"}


@pytest.mark.parametrize(
    "surface, own",
    [
        ("declared_output_fields", frozenset({"size"})),
        ("carried_output_fields", lambda: frozenset({"size"})),
        ("created_output_fields", lambda: (FieldDefinition("size", "int"),)),
    ],
)
def test_a_name_on_any_surface_of_the_plugin_is_the_plugins_promise(monkeypatch: pytest.MonkeyPatch, surface: str, own: Any) -> None:
    step = PassThrough({"schema": _OBSERVED})
    monkeypatch.setattr(step, surface, own)
    assert step.author_promised_output_fields() == {"amount"}


def test_the_reason_names_the_options_and_counts_the_names_of_the_data() -> None:
    both = SchemaPromiseUnmetByRowViolation(
        component="Transform 'work'", absent_fields=("amount",), unnamed_field_count=2, several_inputs=False
    )
    reason = both.to_transform_error_reason()
    assert (reason["reason"], reason["fields"]) == ("missing_field", ["amount"])
    assert "'work'" in reason["error"] and "2 field(s)" in reason["error"]
    extra = SchemaPromiseUnmetByRowViolation(component="Transform 'work'", absent_fields=(), unnamed_field_count=1, several_inputs=False)
    assert extra.to_transform_error_reason() == {"reason": "contract_violation", "error": str(extra)}


def test_the_reason_of_a_batch_is_true_for_a_row_that_brought_the_field() -> None:
    with pytest.raises(SchemaPromiseUnmetByRowViolation) as caught:
        _check_batch([_WITH, _LACKS], [_WITH, _LACKS])
    assert "not every input row brought them" in str(caught.value)
    assert "brought none" not in str(caught.value)


def test_a_row_that_breaks_the_promise_for_another_reason_is_never_released() -> None:
    # The declaration contract refuses this emission before; the check does not rely on that.
    step = PassThrough({"schema": {"mode": "observed", "guaranteed_fields": ["amount"]}})
    with pytest.raises(OrchestrationInvariantError, match="no declaration contract refused it"):
        verify_schema_promises_of_row(transform=step, input_row=_row("id", "amount"), emitted_rows=[_row("id")])


def test_a_violation_without_a_finding_cannot_be_made() -> None:
    with pytest.raises(ValueError, match="requires"):
        SchemaPromiseUnmetByRowViolation(component="Transform 'work'", absent_fields=(), unnamed_field_count=0, several_inputs=False)


def _check_batch(
    brought: list[tuple[str, ...]],
    made: list[tuple[str, ...]],
    *,
    quarantined: Any = None,
    row_for_row: bool = False,
    own_field: bool = False,
) -> None:
    """Check a replicated batch whose buffered rows brought, and whose result rows hold, the named fields."""
    step = BatchReplicate({"schema": {"mode": "observed", "guaranteed_fields": ["amount"]}, "include_copy_index": own_field})
    contract = _row("id", "amount").contract
    rows = [PipelineRow(dict.fromkeys(names, 1), contract) for names in made]
    reason: Any = {"action": "replicated"}
    if quarantined is not None:
        reason["metadata"] = {"quarantined_indices": quarantined}
    verify_schema_promises_of_batch(
        transform=step,
        component="Batch",
        input_rows=[_row(*names) for names in brought],
        result=TransformResult.success_multi(rows, success_reason=reason),
        emitted_rows=rows,
        one_row_per_input=row_for_row,
    )


_WITH, _LACKS = ("id", "amount"), ("id",)


@pytest.mark.parametrize(
    "brought, made, options",
    [
        ([_WITH, _LACKS], [_WITH, _LACKS], {}),
        ([_WITH, _LACKS], [_WITH, _LACKS], {"row_for_row": True}),
        ([_WITH, _LACKS, _WITH], [_LACKS], {"quarantined": [0]}),
    ],
    ids=["one row lacks it", "row for row", "a row that counts lacks it"],
)
def test_the_data_of_a_batch_breaks_the_promise(brought: Any, made: Any, options: Any) -> None:
    with pytest.raises(SchemaPromiseUnmetByRowViolation, match="amount"):
        _check_batch(brought, made, **options)


@pytest.mark.parametrize(
    "brought, made, options",
    [
        ([_WITH, _LACKS], [_WITH], {}),
        ([_WITH, _WITH], [_WITH, _LACKS], {}),
        ([_LACKS, _WITH], [_LACKS, _LACKS], {"row_for_row": True}),
        ([_WITH, _LACKS], [_LACKS], {"quarantined": [1]}),
        ([_LACKS], [_LACKS], {"quarantined": [0]}),
        ([_LACKS], [_LACKS], {"quarantined": "0"}),
        ([_LACKS, _LACKS], [_LACKS], {"row_for_row": True}),
        ([_LACKS, _LACKS], [_LACKS, _LACKS], {"row_for_row": True, "quarantined": [0]}),
        ([_LACKS, _LACKS], [_LACKS, ()], {}),
    ],
    ids=[
        "every made row holds it",
        "every row brought it",
        "row for row, its own row brought it",
        "only the quarantined row lacked it",
        "a result although every row is quarantined",
        "a quarantine record that cannot be read",
        "row for row, another number of rows",
        "row for row, with a quarantine",
        "another field that every row brought is gone too",
    ],
)
def test_the_checks_of_the_batch_itself_keep_the_rest(brought: Any, made: Any, options: Any) -> None:
    _check_batch(brought, made, **options)


def test_a_field_of_the_batchs_own_that_its_contract_does_not_carry_is_left_to_the_contracts() -> None:
    _check_batch([_LACKS], [("id", "copy_index")], own_field=True)
