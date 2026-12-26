"""Run each refused pipeline without the preview check and verify the gate's failures."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import node_states_table, nodes_table
from elspeth.web.composer.state import NodeSpec
from elspeth.web.composer.tools import generation
from tests.helpers.source_check_run import SourceRunOutcome, validate_and_run

_MISMATCH = "gate_expression_type_mismatch_against_source_schema"
_LONG = b"id,status\n" + b"".join(b"%d,ok\n" % number for number in range(120))


def _gate(
    condition: str,
    *,
    node_id: str = "the_gate",
    reads: str = "rows",
    on_true: str = "matched",
    on_false: str = "other",
    on_error: str = "discard",
) -> NodeSpec:
    return NodeSpec(
        id=node_id,
        node_type="gate",
        plugin=None,
        input=reads,
        on_success=None,
        on_error=on_error,
        options={},
        condition=condition,
        routes={"true": on_true, "false": on_false},
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "options", "condition"),
    [
        pytest.param(b"id;status\n1;ok\n2;late\n", {"delimiter": ";"}, "row['status'] == 'ok'", id="semicolon"),
        pytest.param(b"id\tstatus\n1\tok\n2\tlate\n", {"delimiter": "\t"}, "row['status'] == 'ok'", id="tab in a .csv file"),
        pytest.param(b"Report 2026\nid,status\n1,ok\n2,late\n", {"skip_rows": 1}, "row['status'] == 'ok'", id="a title line is skipped"),
        pytest.param(b"1,ok\n2,late\n", {"columns": ["id", "status"]}, "row['status'] == 'ok'", id="no header, declared columns"),
        pytest.param("\ufeffstatus,id\nok,1\nlate,2\n".encode(), {}, "row['status'] == 'ok'", id="byte order mark"),
        pytest.param(
            "\ufeffstatus,id\nok,1\nlate,2\n".encode(), {"encoding": "utf-8-sig"}, "row['status'] == 'ok'", id="byte order mark, utf-8-sig"
        ),
        pytest.param("id,status\n1,ok\n2,late\n".encode("utf-16"), {"encoding": "utf-16"}, "row['status'] == 'ok'", id="utf-16"),
        pytest.param(
            ("id,status\n1,é\n2," + "a" * 8176).encode("punycode"),
            {"encoding": "punycode"},
            "row['status'][0] == 'é'",
            id="a long file whose end decides its first characters",
        ),
        pytest.param(b"id,Order Status\n1,ok\n2,late\n", {}, "row['order_status'] == 'ok'", id="runtime name of a header"),
        pytest.param(b"id,Order Status\n1,ok\n2,late\n", {}, "row['Order Status'] == 'ok'", id="the header as written"),
        pytest.param(
            b"id,Order Status\n1,ok\n2,late\n", {"field_mapping": {"order_status": "state"}}, "row['state'] == 'ok'", id="mapped name"
        ),
        pytest.param(b"id,status\n3\n1,ok\n2,late\n", {}, "row['status'] == 'ok'", id="a short row the source drops"),
    ],
)
async def test_a_correct_gate_runs_whatever_the_form_of_the_file(
    tmp_path: Path, content: bytes, options: dict[str, Any], condition: str
) -> None:
    outcome = await validate_and_run(tmp_path, content, options=options, nodes=(_gate(condition),), output_names=("matched", "other"))

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed", outcome.run
    assert outcome.values("matched", "id") == ["1"]
    assert outcome.values("other", "id") == ["2"]


_ONE_ROW_FAILS = [
    pytest.param("row['status'][0] == 'o'", b"3,\n", id="index out of range"),
    pytest.param("1 / len(row['status']) > 0 and row['status'] == 'ok'", b"3,\n", id="division by zero"),
    pytest.param("row['status'] == 'ok' or (row['status'] == 'odd' and row['id'] > 2)", b"3,odd\n", id="text against number"),
]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("condition", "failing_row"), _ONE_ROW_FAILS)
async def test_one_failing_row_does_not_stop_a_gate_that_says_where_such_rows_go(
    tmp_path: Path, condition: str, failing_row: bytes
) -> None:
    outcome = await validate_and_run(
        tmp_path,
        b"id,status\n1,ok\n" + failing_row + b"2,late\n",
        nodes=(_gate(condition, on_error="failed_rows"),),
        output_names=("matched", "other", "failed_rows"),
    )

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed_with_failures", outcome.run
    assert outcome.values("matched", "id") == ["1"]
    assert outcome.values("other", "id") == ["2"]
    assert outcome.values("failed_rows", "id") == ["3"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_row_that_an_earlier_gate_sends_elsewhere_does_not_count(tmp_path: Path) -> None:
    """The second gate would fail on the row without a status; the first one never sends it there."""
    outcome = await validate_and_run(
        tmp_path,
        b"id,status\n1,ok\n3,\n2,late\n",
        nodes=(
            _gate("row['status'] != ''", node_id="has_status", on_true="with_status", on_false="without_status"),
            _gate("row['status'][0] == 'o'", reads="with_status"),
        ),
        output_names=("matched", "other", "without_status"),
    )

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed", outcome.run
    assert outcome.values("matched", "id") == ["1"]
    assert outcome.values("other", "id") == ["2"]
    assert outcome.values("without_status", "id") == ["3"]


_COPY = NodeSpec(
    id="copy",
    node_type="transform",
    plugin="passthrough",
    input="rows",
    on_success="copied",
    on_error="discard",
    options={"schema": {"mode": "observed"}},
    condition=None,
    routes=None,
    fork_to=None,
    branches=None,
    policy=None,
    merge=None,
)

_NUMBER = "row['amount'] >= 1000"
_TYPO = "row['amuont'] == '5'"
_MAPPING = {"field_mapping": {"order_ref": "reference"}}
_NUMERIC = {"schema": {"mode": "flexible", "fields": ["amount: int"]}}
_SPLIT = _gate("row['id'] != '1'", node_id="split", on_true="checked", on_false="aside")
_QUEUE = replace(_COPY, id="rows", node_type="queue", plugin=None, on_success=None, on_error=None, options={})
_ADD = replace(
    _COPY,
    plugin="value_transform",
    options={
        "schema": {"mode": "observed"},
        "operations": [{"target": "amuont", "expression": "row['amount']"}],
    },
)


def _orders(size: int, *, mixed: bool = False) -> bytes:
    return b"id,amount,kind,Order Ref\n" + "".join(f"{i},5,{'y' if mixed and i == 2 else 'x'},A1\n" for i in range(1, size + 1)).encode()


def _assert_gate_failures(root: Path, count: int) -> None:
    with LandscapeDB.from_url(f"sqlite:///{root / 'runs' / 'audit.db'}", create_tables=False) as db, db.read_only_connection() as conn:
        errors = conn.execute(
            select(node_states_table.c.error_json)
            .join(nodes_table, nodes_table.c.node_id == node_states_table.c.node_id)
            .where(nodes_table.c.plugin_name == "config_gate:the_gate", node_states_table.c.status == "failed")
        ).scalars()
        assert [json.loads(error)["type"] for error in errors] == ["ExpressionEvaluationError"] * count


async def _check_refusal(
    root: Path,
    content: bytes,
    nodes: tuple[NodeSpec, ...],
    failures: int,
    *,
    options: dict[str, Any] | None = None,
    destination: str = "discard",
    aside: bool = False,
    short: bool = False,
) -> None:
    outputs = ("matched", "other") + (("aside",) if aside else ()) + (("rejected",) if destination == "rejected" else ())

    async def run(name: str) -> SourceRunOutcome:
        folder = root / name
        folder.mkdir()
        return await validate_and_run(
            folder, content, options=options, nodes=nodes, output_names=outputs, on_validation_failure=destination
        )

    refused = await run("checked")
    assert (refused.validation["is_valid"], refused.blocking_codes, refused.execute_status) == (False, [_MISMATCH], 422)
    assert refused.run is None
    with patch.object(generation, "compute_proof_diagnostics", return_value=generation.ProofEvaluated(())):
        outcome = await run("unchecked")
    assert outcome.execute_status == 202, outcome.validation
    assert outcome.run is not None
    assert outcome.run["status"] == ("completed_with_failures" if aside or short else "failed"), outcome.run
    if not (aside or short):
        assert "No row reached a success path" in outcome.run["error"]
    assert not outcome.outputs.get("matched") and not outcome.outputs.get("other")
    assert outcome.values("aside", "id") == (["1"] if aside else [])
    assert len(outcome.outputs.get("rejected", [])) == int(short)
    _assert_gate_failures(root / "unchecked", failures)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("size", [2, 120])
@pytest.mark.parametrize("destination", ["discard", "rejected"])
@pytest.mark.parametrize(
    ("condition", "before", "options"),
    [
        (_NUMBER, None, {}),
        (_TYPO, None, {}),
        ("row.get('amuont') >= 5", None, {}),
        ("not (row['amount'] > 5)", None, {}),
        ("row['amount'] + 1 > 5", None, {}),
        ("-row['amount'] < 0", None, {}),
        (_NUMBER, _SPLIT, {}),
        (_TYPO, _SPLIT, {}),
        (_NUMBER, _COPY, {}),
        ("row['order_ref'] == 'A1'", None, _MAPPING),
    ],
)
async def test_a_refused_gate_records_failures_and_delivers_no_rows(
    tmp_path: Path, size: int, destination: str, condition: str, before: NodeSpec | None, options: dict[str, Any]
) -> None:
    aside = before == _SPLIT
    gate = _gate(condition, reads="checked" if aside else "copied" if before else "rows")
    nodes = (before, gate) if before else (gate,)
    await _check_refusal(tmp_path, _orders(size), nodes, size - int(aside), options=options, destination=destination, aside=aside)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "options", "nodes", "failures", "destination"),
    [
        (_LONG + b"short\n", {}, (_gate("row['id'] > 1"),), 120, "rejected"),
        (_LONG + b"short\n", {}, (_gate("row['id'] > 1"),), 120, "discard"),
        (
            _LONG,
            {},
            (replace(_COPY, options={"schema": {"mode": "observed", "guaranteed_fields": []}}), _gate("row['id'] > 1", reads="copied")),
            120,
            "discard",
        ),
        (b"id;status\n1;ok\n2;late\n", {"delimiter": ";"}, (_gate("row['id'] > 1"),), 2, "discard"),
        (b"id,status\n1,ok\n2,late\n", {}, (_gate("row['sttaus'] == 'ok'"),), 2, "discard"),
        (b"id,status\n1,ok\n2,ok,yes\n", {}, (_gate("row['extra'] == 'yes'"),), 1, "rejected"),
        (
            b"id,status\n1,ok\n2,late\n",
            {},
            (_gate("row['id'] != ''", node_id="has_id", on_true="with_id"), _gate("row['id'] > 1", reads="with_id")),
            2,
            "discard",
        ),
    ],
)
async def test_source_options_and_rejected_rows_do_not_rescue_an_impossible_gate(
    tmp_path: Path, content: bytes, options: dict[str, Any], nodes: tuple[NodeSpec, ...], failures: int, destination: str
) -> None:
    await _check_refusal(tmp_path, content, nodes, failures, options=options, destination=destination, short=destination == "rejected")


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("before", [None, _COPY, _gate("row['id'] != ''", node_id="has_id", on_true="copied")])
async def test_a_single_bad_index_costs_only_its_row(tmp_path: Path, before: NodeSpec | None) -> None:
    gate = _gate("row['status'][0] == 'o'", reads="copied" if before else "rows")
    outcome = await validate_and_run(
        tmp_path, b"id,status\n1,ok\n3,\n2,late\n", nodes=(before, gate) if before else (gate,), output_names=("matched", "other")
    )
    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed_with_failures"
    assert outcome.values("matched", "id") == ["1"]
    assert outcome.values("other", "id") == ["2"]
    _assert_gate_failures(tmp_path, 1)


_SHORT_CIRCUIT = "row['kind'] == 'x' or row['amuont'] == '5'"


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("size", [2, 120])
@pytest.mark.parametrize("destination", ["discard", "rejected"])
@pytest.mark.parametrize(
    ("condition", "options", "case"),
    [
        ("len(row['amount']) > '3'", {}, "length"),
        (_NUMBER, {}, "numbers"),
        (_TYPO, {}, "extra"),
        ("row['Order Ref'] == 'A1'", {}, "header"),
        ("row['order_ref'] == 'A1'", {}, "normalized"),
        ("row['Order Ref'] == 'A1'", _MAPPING, "original"),
        ("row['reference'] == 'A1'", _MAPPING, "mapped"),
        (_TYPO, {}, "created"),
        (_NUMBER, _NUMERIC, "typed"),
        (_SHORT_CIRCUIT, {}, "skipped"),
        (_SHORT_CIRCUIT, {}, "mixed"),
    ],
)
async def test_admitted_conditions_report_only_sample_failures_and_route_the_right_rows(
    tmp_path: Path, size: int, destination: str, condition: str, options: dict[str, Any], case: str
) -> None:
    second = None
    if case == "numbers":
        second = (b"id,amount\nsecond,1000\n", _NUMERIC)
    elif case == "extra":
        second = (b"id,amuont\nsecond,5\n", {})
    gate = _gate(condition, reads="copied" if case == "created" else "rows")
    nodes = (_QUEUE, gate) if second else (_ADD, gate) if case == "created" else (gate,)
    outputs = ("matched", "other") + (("rejected",) if destination == "rejected" else ())
    original = generation.compute_proof_diagnostics
    findings: list[list[str]] = []

    def observe(*args: Any, **kwargs: Any) -> Any:
        proof = original(*args, **kwargs)
        assert isinstance(proof, generation.ProofEvaluated)
        findings.append([entry["severity"] for entry in proof.diagnostics if entry["code"] == _MISMATCH])
        return proof

    with patch.object(generation, "compute_proof_diagnostics", observe):
        outcome = await validate_and_run(
            tmp_path,
            _orders(size, mixed=case == "mixed"),
            options=options,
            nodes=nodes,
            second_csv=second,
            output_names=outputs,
            on_validation_failure=destination,
        )
    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202), outcome.validation
    failures = size if second or case == "length" else int(case == "mixed")
    assert findings and all(result == (["warning"] if failures else []) for result in findings), findings
    status = "failed" if case == "length" else "completed_with_failures" if failures else "completed"
    assert outcome.run is not None and outcome.run["status"] == status, outcome.run
    ids = [str(i) for i in range(1, size + 1) if case != "mixed" or i != 2]
    matched = ["second"] if second else [] if case in ("length", "typed") else ids
    assert outcome.values("matched", "id") == matched
    assert outcome.values("other", "id") == (ids if case == "typed" else [])
    assert not outcome.outputs.get("rejected")
    _assert_gate_failures(tmp_path, failures)
