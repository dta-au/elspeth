"""A step or output that needs a number and gets the text of a CSV file is refused only when no row can get past it.

Each case goes through the real routes, preflight, source and engine. What the
check lets through has to run and to deliver the rows that go another way; what
it refuses is run once more without the check, and has to deliver no row.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.web.composer.state import NodeSpec
from elspeth.web.composer.tools import generation
from tests.helpers.source_check_run import validate_and_run

_BATCH = "aggregation_numeric_value_field_type_mismatch_against_source_schema"
_DECLARED = "declared_input_type_mismatch_against_source_schema"
_FILE = b"id,status\n1,ok\n2,ok\n3,late\n"
# One row more than the 100 the check samples.
_LONG = b"id,status\n" + b"".join(b"%d,ok\n" % number for number in range(101))
_NUMBER = {"mode": "flexible", "fields": ["id: int"]}


def _node(node_id: str, node_type: Any, reads: str, **fields: Any) -> NodeSpec:
    values: dict[str, Any] = {
        "plugin": None,
        "on_success": None,
        "on_error": None,
        "options": {},
        "condition": None,
        "routes": None,
        "fork_to": None,
        "branches": None,
        "policy": None,
        "merge": None,
        **fields,
    }
    return NodeSpec(id=node_id, node_type=node_type, input=reads, **values)


def _split(condition: str, to: str) -> NodeSpec:
    return _node("split", "gate", "rows", condition=condition, routes={"true": to, "false": "other"}, on_error="discard")


def _copy(node_id: str, reads: str, to: str) -> NodeSpec:
    return _node(
        node_id, "transform", reads, plugin="passthrough", on_success=to, on_error="discard", options={"schema": {"mode": "observed"}}
    )


def _typed(reads: str = "rows") -> NodeSpec:
    return replace(_copy("needs_number", reads, "matched"), options={"schema": _NUMBER})


def _stats(reads: str = "rows") -> NodeSpec:
    return _node(
        "needs_number",
        "aggregation",
        reads,
        plugin="batch_stats",
        on_success="matched",
        on_error="discard",
        options={"schema": {"mode": "observed"}, "value_field": "id"},
        trigger={"count": 2},
        output_mode="transform",
    )


def _by_status(**routes: str) -> NodeSpec:
    return _node("split", "gate", "rows", condition="row['status']", routes=routes, on_error="discard")


_FORK = _node("fan", "gate", "rows", condition="True", routes={"true": "fork", "false": "fork"}, on_error="discard", fork_to=("a", "b"))
_NEVER = "row['status'] == 'never'"
_LATE = "row['status'] == 'late'"

_SOME_ROWS_GET_THROUGH = [
    pytest.param((_split(_NEVER, "typed"), _stats("typed")), {}, "completed", ["1", "2", "3"], id="batch step, no row"),
    pytest.param((_split(_LATE, "typed"), _stats("typed")), {}, "completed_with_failures", ["1", "2"], id="batch step, one row"),
    pytest.param(
        (_by_status(ok="typed", late="other"), _typed("typed")),
        {},
        "completed_with_failures",
        ["3"],
        id="step, a label of its own for one row",
    ),
    pytest.param((_split("False", "typed"), _typed("typed")), {}, "completed", ["1", "2", "3"], id="step, a constant that sends it no row"),
    pytest.param((_split(_NEVER, "typed"), _typed("typed")), {}, "completed", ["1", "2", "3"], id="step, no row"),
    pytest.param((_split(_LATE, "typed"), _typed("typed")), {}, "completed_with_failures", ["1", "2"], id="step, one row"),
    pytest.param((_split(_NEVER, "matched"),), {"matched": _NUMBER}, "completed", ["1", "2", "3"], id="output, no row"),
    pytest.param((_split(_LATE, "matched"),), {"matched": _NUMBER}, "completed_with_failures", ["1", "2"], id="output, one row"),
    pytest.param(
        (_FORK, _copy("copy", "a", "other"), _typed("b")), {}, "completed_with_failures", ["1", "2", "3"], id="a copy goes another way"
    ),
]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("nodes", "schemas", "status", "delivered"), _SOME_ROWS_GET_THROUGH)
async def test_a_pipeline_that_delivers_rows_is_not_refused(
    tmp_path: Path, nodes: tuple[NodeSpec, ...], schemas: dict[str, Any], status: str, delivered: list[str]
) -> None:
    outcome = await validate_and_run(tmp_path, _FILE, nodes=nodes, output_names=("matched", "other"), output_schemas=schemas)

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == status, outcome.run
    assert sorted(outcome.values("other", "id")) == delivered


_NO_ROW_GETS_THROUGH = [
    pytest.param(
        _FILE,
        (_by_status(ok="typed", early="other"), _typed("typed")),
        {},
        _DECLARED,
        id="step, the other rows have a label without a route",
    ),
    pytest.param(_LONG, (_split("True", "typed"), _typed("typed")), {}, _DECLARED, id="step, a constant sends it every row"),
    pytest.param(_FILE, (_stats(),), {}, _BATCH, id="batch step"),
    pytest.param(_LONG, (_stats(),), {}, _BATCH, id="batch step, more rows than the sample"),
    pytest.param(_FILE, (_split("row['id'] != ''", "typed"), _stats("typed")), {}, _BATCH, id="batch step, a gate sends it every row"),
    pytest.param(_FILE, (_typed(),), {}, _DECLARED, id="step"),
    pytest.param(_LONG, (_copy("copy", "rows", "copied"), _typed("copied")), {}, _DECLARED, id="step behind a copy, more rows"),
    pytest.param(_FILE, (_split("row['id'] != ''", "typed"), _typed("typed")), {}, _DECLARED, id="step, a gate sends it every row"),
    pytest.param(_FILE, (_copy("copy", "rows", "matched"),), {"matched": _NUMBER}, _DECLARED, id="output"),
    pytest.param(
        _LONG,
        (
            _FORK,
            _copy("copy_a", "a", "a_out"),
            _copy("copy_b", "b", "b_out"),
            _node("merged", "coalesce", "a_out", branches={"a": "a_out", "b": "b_out"}, policy="require_all", merge="union"),
            _typed("merged"),
        ),
        {},
        _DECLARED,
        id="step behind a merge of copies",
    ),
    pytest.param(
        _LONG,
        (
            _FORK,
            _copy("copy_a", "a", "a_out"),
            _copy("copy_b", "b", "b_out"),
            _node("merged", "row_union", "a_out", on_success="all_copies", branches={"a": "a_out", "b": "b_out"}),
            _typed("all_copies"),
        ),
        {},
        _DECLARED,
        id="step behind a union of copies",
    ),
]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "nodes", "schemas", "code"), _NO_ROW_GETS_THROUGH)
async def test_a_pipeline_that_can_deliver_no_row_is_refused(
    tmp_path: Path, content: bytes, nodes: tuple[NodeSpec, ...], schemas: dict[str, Any], code: str
) -> None:
    names = ("matched", "other") if any(node.id == "split" for node in nodes) else ("matched",)
    outcome = await validate_and_run(tmp_path, content, nodes=nodes, output_names=names, output_schemas=schemas)

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (False, [code], 422)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "nodes", "schemas", "code"), _NO_ROW_GETS_THROUGH)
async def test_what_the_check_refuses_delivers_no_row_in_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes, nodes: tuple[NodeSpec, ...], schemas: dict[str, Any], code: str
) -> None:
    monkeypatch.setattr(generation, "compute_proof_diagnostics", lambda state, *, context: generation.ProofEvaluated(()))
    names = ("matched", "other") if any(node.id == "split" for node in nodes) else ("matched",)

    outcome = await validate_and_run(tmp_path, content, nodes=nodes, output_names=names, output_schemas=schemas)

    assert outcome.execute_status == 202
    assert outcome.run is not None and outcome.run["status"] in ("failed", "completed_with_failures"), outcome.run
    assert not any(outcome.outputs.values())


_MANY = tuple(f"f{number:02}" for number in range(16))


def _many_numbers(steps: int) -> tuple[NodeSpec, ...]:
    """Convert sixteen columns to numbers, then pass them through ``steps`` steps that each declare all of them."""
    conversions = [{"field": name, "to": "int"} for name in _MANY]
    convert = replace(
        _copy("convert", "rows", "c0"), plugin="type_coerce", options={"schema": {"mode": "observed"}, "conversions": conversions}
    )
    schema = {"mode": "flexible", "fields": [f"{name}: int" for name in _MANY]}
    return (
        convert,
        *(
            replace(
                _copy(f"step_{number}", f"c{number}", f"c{number + 1}" if number + 1 < steps else "matched"), options={"schema": schema}
            )
            for number in range(steps)
        ),
    )


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("steps", [15, 16, 17])
async def test_the_number_of_declared_fields_never_refuses_a_pipeline(tmp_path: Path, steps: int) -> None:
    content = (",".join(_MANY) + "\n" + ",".join("7" for _ in _MANY) + "\n").encode()

    outcome = await validate_and_run(tmp_path, content, nodes=_many_numbers(steps), output_names=("matched",))

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed", outcome.run
    assert outcome.values("matched", "f15") == ["7"]


def _two_ways(*, wide_first: bool, second_needs_number: bool) -> tuple[NodeSpec, ...]:
    """One row goes to a step with sixteen findings, the other to a step with one or none."""
    split = _node("split", "gate", "rows", condition="row['id'] == '1'", routes={"true": "wide", "false": "narrow"}, on_error="discard")
    wide = replace(
        _copy("wide_step", "wide", "matched"), options={"schema": {"mode": "flexible", "fields": [f"{name}: int" for name in _MANY]}}
    )
    narrow = _copy("narrow_step", "narrow", "other")
    if second_needs_number:
        narrow = replace(narrow, options={"schema": {"mode": "flexible", "fields": ["f00: int"]}})
    return (split, wide, narrow) if wide_first else (split, narrow, wide)


_TWO_ROWS = ("id," + ",".join(_MANY) + "\n" + "".join(f"{number}," + ",".join("x" for _ in _MANY) + "\n" for number in (1, 2))).encode()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("wide_first", [True, False])
@pytest.mark.parametrize("second_needs_number", [True, False])
async def test_the_verdict_counts_findings_that_are_not_listed(tmp_path: Path, wide_first: bool, second_needs_number: bool) -> None:
    nodes = _two_ways(wide_first=wide_first, second_needs_number=second_needs_number)

    outcome = await validate_and_run(tmp_path, _TWO_ROWS, nodes=nodes, output_names=("matched", "other"))

    if second_needs_number:
        assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (False, [_DECLARED] * 16, 422)
        assert {error["component_id"] for error in outcome.validation["errors"]} == {"wide_step", "narrow_step"}
    else:
        assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
        assert outcome.values("other", "id") == ["2"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_pipeline_with_findings_that_are_not_listed_delivers_no_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(generation, "compute_proof_diagnostics", lambda state, *, context: generation.ProofEvaluated(()))

    outcome = await validate_and_run(
        tmp_path, _TWO_ROWS, nodes=_two_ways(wide_first=True, second_needs_number=True), output_names=("matched", "other")
    )

    assert outcome.run is not None and outcome.run["status"] in ("failed", "completed_with_failures"), outcome.run
    assert not any(outcome.outputs.values())


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("encoding", "header", "value"),
    [("punycode", "aé", "x" * 8188), ("idna", "x", "a")],
)
async def test_the_reader_can_deliver_a_mapped_column(tmp_path: Path, encoding: str, header: str, value: str) -> None:
    outcome = await validate_and_run(
        tmp_path, f"{header}\n{value}\n".encode(encoding), options={"encoding": encoding, "field_mapping": {header: "z"}}
    )
    assert (outcome.blocking_codes, outcome.execute_status) == ([], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed"
    assert outcome.values("rows", "z") == [value]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_only_a_later_row_gets_through(tmp_path: Path) -> None:
    content = b"id,status\n" + b"1,ok\n" * 100 + b"2,late\n"
    outcome = await validate_and_run(
        tmp_path, content, nodes=(_split("row['status'] == 'ok'", "typed"), _typed("typed")), output_names=("matched", "other")
    )
    assert outcome.execute_status == 202 and outcome.values("other", "id") == ["2"]
    (warning,) = [item for item in outcome.validation["warnings"] if item["warning_code"] == _DECLARED]
    assert "later rows" in warning["message"] and "Other rows may get through" not in warning["message"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_rejection_output_is_not_an_ordinary_delivery(tmp_path: Path) -> None:
    outcome = await validate_and_run(
        tmp_path, b"id\na\nb,c\n", output_names=("rows", "rejected"), output_schemas={"rows": _NUMBER}, on_validation_failure="rejected"
    )
    assert outcome.execute_status == 202 and outcome.run is not None
    assert not outcome.values("rows", "id") and outcome.outputs["rejected"]
    (warning,) = [item for item in outcome.validation["warnings"] if item["warning_code"] == _DECLARED]
    assert "rejection output" in warning["message"] and "Other rows may get through" not in warning["message"]
