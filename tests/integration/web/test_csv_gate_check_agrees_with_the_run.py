"""The check of a gate over an uploaded CSV file refuses only what is certain to fail in the run.

Each case goes through the real routes, preflight, source and engine. What the
check lets through has to run and to route the right rows; what it refuses is
run once more without the check, and has to fail.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.web.composer.state import NodeSpec
from elspeth.web.composer.tools import generation
from tests.helpers.source_check_run import validate_and_run

_MISMATCH = "gate_expression_type_mismatch_against_source_schema"
_LONG = b"id,status\n" + b"".join(b"%d,ok\n" % number for number in range(120))


def _gate(
    condition: str,
    *,
    node_id: str = "the_gate",
    reads: str = "rows",
    on_true: str = "matched",
    on_false: str = "other",
    on_error: str | None = None,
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


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_rejected_row_beyond_the_sample_can_be_delivered(tmp_path: Path) -> None:
    """No row gets through the gate, but the run hands the short row to an output, so it is not refused."""
    outcome = await validate_and_run(
        tmp_path,
        _LONG + b"short\n",
        nodes=(_gate("row['id'] > 1", on_false="matched", on_error="discard"),),
        output_names=("matched", "rejected"),
        on_validation_failure="rejected",
    )

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (True, [], 202)
    assert outcome.run is not None and outcome.run["status"] == "completed_with_failures", outcome.run
    assert len(outcome.outputs["rejected"]) == 1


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

_CERTAIN_TO_FAIL = [
    pytest.param(
        _LONG + b"short\n", {}, (_gate("row['id'] > 1", on_error="discard"),), id="text against number, more rows than the sample"
    ),
    pytest.param(
        _LONG,
        {},
        (
            replace(_COPY, options={"schema": {"mode": "observed", "guaranteed_fields": []}}),
            _gate("row['id'] > 1", reads="copied", on_error="discard"),
        ),
        id="text against number behind a copy that guarantees no field",
    ),
    pytest.param(b"id,status\n1,ok\n2,late\n", {}, (_gate("row['id'] > 1"),), id="text against number"),
    pytest.param(b"id,status\n1,ok\n2,late\n", {}, (_gate("row['id'] > 1", on_error="discard"),), id="text against number, on_error"),
    pytest.param(
        b"id,status\n1,ok\n2,late\n",
        {},
        (
            _gate("row['id'] != ''", node_id="has_id", on_true="with_id", on_false="other"),
            _gate("row['id'] > 1", reads="with_id", on_error="discard"),
        ),
        id="text against number behind a gate, on_error",
    ),
    pytest.param(b"id;status\n1;ok\n2;late\n", {"delimiter": ";"}, (_gate("row['id'] > 1"),), id="text against number, semicolon"),
    pytest.param(b"id,status\n1,ok\n2,late\n", {}, (_gate("row['sttaus'] == 'ok'"),), id="misspelt field"),
    pytest.param(b"id,status\n1,ok\n3,\n2,late\n", {}, (_gate("row['status'][0] == 'o'"),), id="one failing row and no on_error"),
    pytest.param(
        b"id,status\n1,ok\n3,\n2,late\n",
        {},
        (
            _gate("row['id'] != ''", node_id="has_id", on_true="with_id", on_false="other"),
            _gate("row['status'][0] == 'o'", reads="with_id"),
        ),
        id="one failing row that an earlier gate lets through",
    ),
    pytest.param(
        b"id,status\n1,ok\n3,\n2,late\n", {}, (_COPY, _gate("row['status'][0] == 'o'", reads="copied")), id="one failing row behind a copy"
    ),
]


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "options", "nodes"), _CERTAIN_TO_FAIL)
async def test_what_is_certain_to_fail_is_refused(
    tmp_path: Path, content: bytes, options: dict[str, Any], nodes: tuple[NodeSpec, ...]
) -> None:
    outcome = await validate_and_run(tmp_path, content, options=options, nodes=nodes, output_names=("matched", "other"))

    assert (outcome.validation["is_valid"], outcome.blocking_codes, outcome.execute_status) == (False, [_MISMATCH], 422)


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "options", "nodes"), _CERTAIN_TO_FAIL)
async def test_what_the_check_refuses_fails_in_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes, options: dict[str, Any], nodes: tuple[NodeSpec, ...]
) -> None:
    monkeypatch.setattr(generation, "compute_proof_diagnostics", lambda state, *, context: generation.ProofEvaluated(()))

    outcome = await validate_and_run(tmp_path, content, options=options, nodes=nodes, output_names=("matched", "other"))

    assert outcome.execute_status == 202
    assert outcome.run is not None and outcome.run["status"] == "failed", outcome.run
    # The gate is the cause: its error ends the run, or its on_error took every row.
    assert "ExpressionEvaluationError" in outcome.run["error"] or "No row reached a success path" in outcome.run["error"]
