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
_LONG = b"id,status\n" + b"".join(b"%d,ok\n" % number for number in range(120))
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


_FORK = _node("fan", "gate", "rows", condition="True", routes={"true": "fork", "false": "fork"}, on_error="discard", fork_to=("a", "b"))
_NEVER = "row['status'] == 'never'"
_LATE = "row['status'] == 'late'"

_SOME_ROWS_GET_THROUGH = [
    pytest.param((_split(_NEVER, "typed"), _stats("typed")), {}, "completed", ["1", "2", "3"], id="batch step, no row"),
    pytest.param((_split(_LATE, "typed"), _stats("typed")), {}, "completed_with_failures", ["1", "2"], id="batch step, one row"),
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
