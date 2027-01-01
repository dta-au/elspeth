"""The preview check of a CSV file against the run: what it refuses delivers no row, and what delivers rows is not refused."""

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
from elspeth.web.composer.state import CompositionState, NodeSpec
from elspeth.web.composer.tools import generation
from tests.helpers.source_check_run import SourceRunOutcome, validate_and_run
from tests.helpers.source_proof import checked_source_proof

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
    pytest.param("row['status'] if row['id'] == '3' else row['status'] == 'ok'", b"3,unmatched\n", id="no matching route"),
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
    (warning,) = [item for item in outcome.validation["warnings"] if item["warning_code"] == _MISMATCH]
    assert warning["component_id"] == "the_gate"
    assert "on_error" in warning["message"]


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


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("condition", "content"), [("True", b"x\na\n"), ("row['x'] == 'a'", b"x\na\nb\n")])
async def test_a_gate_without_a_matching_route_does_not_block_other_deliveries(tmp_path: Path, condition: str, content: bytes) -> None:
    outcome = await validate_and_run(
        tmp_path,
        content,
        nodes=(_gate(condition, node_id="first", on_true="good", on_false="check"), _gate("'none'", reads="check")),
        output_names=("good", "matched", "other"),
    )
    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.values("good", "x") == ["a"]
    assert any(item["warning_code"] == _MISMATCH for item in outcome.validation["warnings"])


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


async def _check_gate_verdict(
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

    checked = await run("checked")
    if aside or short or (destination == "rejected" and failures > 100):
        assert (checked.validation["is_valid"], checked.blocking_codes, checked.execute_status) == (True, [], 202)
        assert [w["component_id"] for w in checked.validation["warnings"] if w["warning_code"] == _MISMATCH] == ["the_gate"]
        outcome = checked
        run_dir = root / "checked"
    else:
        assert (checked.validation["is_valid"], checked.blocking_codes, checked.execute_status) == (False, [_MISMATCH], 422)
        assert checked.run is None
        with patch.object(generation, "compute_proof_diagnostics", return_value=generation.ProofEvaluated(())):
            outcome = await run("unchecked")
        run_dir = root / "unchecked"
    assert outcome.execute_status == 202, outcome.validation
    assert outcome.run is not None
    assert outcome.run["status"] == ("completed_with_failures" if aside or short else "failed"), outcome.run
    if not (aside or short):
        assert "No row reached a success path" in outcome.run["error"]
    assert not outcome.outputs.get("matched") and not outcome.outputs.get("other")
    assert outcome.values("aside", "id") == (["1"] if aside else [])
    assert len(outcome.outputs.get("rejected", [])) == int(short)
    _assert_gate_failures(run_dir, failures)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_neither_csv_source_gets_a_row_through_its_gate(tmp_path: Path) -> None:
    async def run(name: str) -> SourceRunOutcome:
        folder = tmp_path / name
        folder.mkdir()
        return await validate_and_run(
            folder,
            _orders(2),
            second_csv=(b"id,amount\nsecond,1000\n", {}),
            second_on_success="refunds",
            nodes=(
                _gate(_NUMBER, node_id="order_gate"),
                _gate(_NUMBER, node_id="refund_gate", reads="refunds", on_true="large", on_false="small"),
            ),
            output_names=("matched", "other", "large", "small"),
        )

    checked = await run("checked")
    assert (checked.validation["is_valid"], checked.blocking_codes, checked.execute_status) == (False, [_MISMATCH, _MISMATCH], 422)
    assert {error["component_id"] for error in checked.validation["errors"]} == {"order_gate", "refund_gate"}
    assert checked.run is None

    with patch.object(generation, "compute_proof_diagnostics", return_value=generation.ProofEvaluated(())):
        outcome = await run("unchecked")
    assert outcome.execute_status == 202, outcome.validation
    assert outcome.run is not None and outcome.run["status"] == "failed", outcome.run
    assert "No row reached a success path" in outcome.run["error"]
    assert not any(outcome.outputs.values())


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
async def test_gate_failures_allow_a_separate_delivery(
    tmp_path: Path, size: int, destination: str, condition: str, before: NodeSpec | None, options: dict[str, Any]
) -> None:
    aside = before == _SPLIT
    gate = _gate(condition, reads="checked" if aside else "copied" if before else "rows")
    nodes = (before, gate) if before else (gate,)
    await _check_gate_verdict(tmp_path, _orders(size), nodes, size - int(aside), options=options, destination=destination, aside=aside)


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
async def test_gate_verdict_accounts_for_source_options_and_rejected_rows(
    tmp_path: Path, content: bytes, options: dict[str, Any], nodes: tuple[NodeSpec, ...], failures: int, destination: str
) -> None:
    await _check_gate_verdict(tmp_path, content, nodes, failures, options=options, destination=destination, short=destination == "rejected")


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
    findings: list[list[str]] = []

    def observe(
        state: CompositionState, *, context: generation.ComposerProofContext | generation._AuthoritativeProofContext | None
    ) -> generation.ProofEvaluated:
        proof = checked_source_proof(state, context=context)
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


_AGGREGATION = "aggregation_numeric_value_field_type_mismatch_against_source_schema"
_DECLARED = "declared_input_type_mismatch_against_source_schema"
_AMOUNTS = b"id,amount\n1,5\n2,12\n3,40\n"


def _step(plugin: str, options: dict[str, Any], *, node_id: str = "the_step", guaranteed: bool = True) -> NodeSpec:
    schema = {"mode": "observed", **({"guaranteed_fields": ["id"]} if guaranteed else {})}
    return replace(_COPY, id=node_id, plugin=plugin, options={"schema": schema, **options})


def _coerce(to: str, *, guaranteed: bool = True) -> NodeSpec:
    return _step("type_coerce", {"conversions": [{"field": "amount", "to": to}]}, guaranteed=guaranteed)


def _written(expression: str) -> NodeSpec:
    return _step("value_transform", {"operations": [{"target": "amount", "expression": expression}]})


def _consumer(kind: str, reads: str) -> tuple[NodeSpec, dict[str, Any], str]:
    """The step that needs a number, the schema of the outputs, and the code of its refusal."""
    observed: dict[str, Any] = {"mode": "observed"}
    if kind == "gate":
        return _gate("row['amount'] > 1", reads=reads, on_false="matched"), observed, _MISMATCH
    if kind == "aggregation":
        options = {"schema": observed, "value_field": "amount"}
        node = replace(_COPY, id="stats", node_type="aggregation", plugin="batch_stats", input=reads, on_success="matched", options=options)
        return replace(node, trigger={"count": 3}, output_mode="transform"), observed, _AGGREGATION
    typed = {"mode": "flexible", "fields": ["amount: int?" if kind.endswith("?") else "amount: int"]}
    declares = kind.startswith("step")
    last = replace(_COPY, id="last", input=reads, on_success="matched", options={"schema": typed if declares else observed})
    return last, observed if declares else typed, _DECLARED


_CONSUMERS = ["gate", "aggregation", "step", "step?", "output?"]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", _CONSUMERS)
@pytest.mark.parametrize(
    "step",
    [
        pytest.param(_coerce("int"), id="converted, only the id guaranteed"),
        pytest.param(_coerce("int", guaranteed=False), id="converted, nothing guaranteed"),
        pytest.param(_written("7"), id="set to a number"),
    ],
)
async def test_a_number_that_a_step_wrote_is_not_judged_by_the_text_in_the_file(tmp_path: Path, step: NodeSpec, consumer: str) -> None:
    node, schema, _ = _consumer(consumer, "copied")
    outcome = await validate_and_run(tmp_path, _AMOUNTS, nodes=(step, node), output_names=("matched",), output_schema=schema)

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202), outcome.validation
    assert outcome.run is not None and outcome.run["status"] == "completed", outcome.run
    assert len(outcome.outputs["matched"]) == (1 if consumer == "aggregation" else 3)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", ["step?", "output?"])
async def test_text_that_may_be_empty_is_no_proof_against_an_optional_number(tmp_path: Path, consumer: str) -> None:
    node, schema, _ = _consumer(consumer, "copied")
    step = _written("'z' if row['id'] == '1' else None")
    outcome = await validate_and_run(tmp_path, _AMOUNTS, nodes=(step, node), output_names=("matched",), output_schema=schema)

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202), outcome.validation
    assert outcome.run is not None and outcome.run["status"] == "completed_with_failures", outcome.run
    assert outcome.values("matched", "id") == ["2", "3"]


_TEXT = {
    "straight": None,
    "copied": _COPY,
    "shortened": _step("truncate", {"fields": {"amount": 1}}),
    "another field converted": _step("type_coerce", {"conversions": [{"field": "id", "to": "int"}]}),
}
#: A gate is judged by the values of the file, so a step that writes new ones leaves it unjudged.
#: A step or output that takes a number after a text that always arrives is refused earlier, when the graph is built.
_TEXT_WRITTEN_ANEW = {"converted to text": _coerce("str"), "set to a text": _written("'z'")}
_REFUSED_WITH_THE_GRAPH = [("converted to text", "step"), *(("set to a text", kind) for kind in ("step", "step?", "output?"))]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "consumer"),
    [pytest.param(step, consumer, id=f"{name}, {consumer}") for name, step in _TEXT.items() for consumer in _CONSUMERS]
    + [
        pytest.param(step, consumer, id=f"{name}, {consumer}")
        for name, step in _TEXT_WRITTEN_ANEW.items()
        for consumer in _CONSUMERS
        if consumer != "gate" and (name, consumer) not in _REFUSED_WITH_THE_GRAPH
    ],
)
async def test_text_that_reaches_a_step_that_needs_a_number_is_refused(tmp_path: Path, step: NodeSpec | None, consumer: str) -> None:
    node, schema, code = _consumer(consumer, "copied" if step else "rows")
    nodes = (step, node) if step else (node,)
    checked, unchecked = tmp_path / "checked", tmp_path / "unchecked"
    checked.mkdir()
    unchecked.mkdir()
    refused = await validate_and_run(checked, _AMOUNTS, nodes=nodes, output_names=("matched",), output_schema=schema)
    assert (refused.validation["is_valid"], refused.blocking_codes, refused.execute_status) == (False, [code], 422)

    with patch.object(generation, "compute_proof_diagnostics", return_value=generation.ProofEvaluated(())):
        outcome = await validate_and_run(unchecked, _AMOUNTS, nodes=nodes, output_names=("matched",), output_schema=schema)
    assert outcome.run is not None and outcome.run["status"] in ("failed", "completed_with_failures"), outcome.run
    assert not outcome.outputs.get("matched")


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "consumer"), _REFUSED_WITH_THE_GRAPH)
async def test_a_text_that_always_arrives_is_refused_where_a_number_is_taken(tmp_path: Path, name: str, consumer: str) -> None:
    """An optional number may be missing, but it is never a text, so every row would fail."""
    node, schema, _ = _consumer(consumer, "copied")
    outcome = await validate_and_run(
        tmp_path, _AMOUNTS, nodes=(_TEXT_WRITTEN_ANEW[name], node), output_names=("matched",), output_schema=schema
    )

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (False, [None], 422), outcome.validation
    (refusal,) = [check for check in outcome.validation["checks"] if check["name"] == "graph_structure"]
    assert not refusal["passed"]
    assert "declares 'amount' as int" in refusal["detail"] and "rows provably arrive typed str" in refusal["detail"]
    assert outcome.run is None


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", _CONSUMERS)
async def test_text_of_two_sources_is_left_to_the_run(tmp_path: Path, consumer: str) -> None:
    """The check reads one file at a time; what the other source brings is unknown to it, so it does not refuse."""
    node, schema, _ = _consumer(consumer, "rows")
    outcome = await validate_and_run(
        tmp_path, _AMOUNTS, nodes=(_QUEUE, node), second_csv=(_AMOUNTS, {}), output_names=("matched",), output_schema=schema
    )

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202), outcome.validation
    assert outcome.run is not None and outcome.run["status"] in ("failed", "completed_with_failures"), outcome.run
    assert not outcome.outputs.get("matched")


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("consumer", _CONSUMERS)
async def test_numbers_of_a_second_source_are_not_refused_for_the_text_of_the_first(tmp_path: Path, consumer: str) -> None:
    node, schema, _ = _consumer(consumer, "rows")
    if node.trigger is not None:
        node = replace(node, trigger={"count": 1})
    outcome = await validate_and_run(
        tmp_path,
        _AMOUNTS,
        nodes=(_QUEUE, node),
        second_csv=(b"id,amount\nsecond,1000\n", _NUMERIC),
        output_names=("matched",),
        output_schema=schema,
    )

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202), outcome.validation
    assert outcome.run is not None and outcome.run["status"] == "completed_with_failures", outcome.run
    assert len(outcome.outputs["matched"]) == 1
