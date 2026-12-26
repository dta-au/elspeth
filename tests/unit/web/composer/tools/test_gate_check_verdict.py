"""When a gate condition fails on a sampled CSV row, the check refuses only what is certain to fail in the run.

Without ``on_error`` one failing row ends the run, so one sampled row that
fails and provably reaches the gate is enough. With ``on_error`` only the
failing rows leave the pipeline: the run fails for certain when every row of
the source does, and the source is the only one. Of a file longer than the
sample that is known when the condition fails for any text. All else is a
warning.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.core.expression_parser import _ExpressionEvaluator
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools import generation

_BLOB_ID = "11111111-1111-4111-8111-111111111111"
_MISMATCH = "gate_expression_type_mismatch_against_source_schema"
_ONE_BAD_ROW = b"id,status\n1,ok\n2,\n3,late\n"
_FIRST_LETTER = "row['status'][0] == 'o'"
_LONGER_THAN_THE_SAMPLE = b"id,status\n" + b"1,ok\n" * 101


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


def _gate(
    condition: str,
    *,
    node_id: str = "the_gate",
    reads: str = "rows",
    on_error: str | None = None,
    on_true: str = "out",
    on_false: str = "out",
    fork_to: tuple[str, ...] | None = None,
) -> NodeSpec:
    return _node(
        node_id, "gate", reads, condition=condition, routes={"true": on_true, "false": on_false}, on_error=on_error, fork_to=fork_to
    )


def _transform(plugin: str, options: Mapping[str, Any], *, reads: str = "rows", on_success: str = "after") -> NodeSpec:
    return _node("the_step", "transform", reads, plugin=plugin, on_success=on_success, on_error="discard", options=options)


def _found(
    content: bytes,
    *nodes: NodeSpec,
    on_success: str = "rows",
    options: Mapping[str, Any] | None = None,
    plugin: str = "csv",
    other_sources: Mapping[str, SourceSpec] | None = None,
    on_validation_failure: str = "discard",
    also_blocks: tuple[str, ...] = (),
) -> list[tuple[str, str]]:
    """``(node, severity)`` of every gate finding over ``content``, in the order of the nodes."""
    return [
        (found["evidence_locator"]["node_id"], found["severity"])
        for found in _diagnostics(
            content,
            *nodes,
            on_success=on_success,
            options=options,
            plugin=plugin,
            other_sources=other_sources,
            on_validation_failure=on_validation_failure,
            also_blocks=also_blocks,
        )
    ]


def _diagnostics(
    content: bytes,
    *nodes: NodeSpec,
    on_success: str = "rows",
    options: Mapping[str, Any] | None = None,
    plugin: str = "csv",
    other_sources: Mapping[str, SourceSpec] | None = None,
    on_validation_failure: str = "discard",
    also_blocks: tuple[str, ...] = (),
) -> list[Mapping[str, Any]]:
    """The gate findings; ``also_blocks`` names the other codes that refuse the pipeline, so that none goes unseen."""
    source = SourceSpec(
        plugin=plugin,
        on_success=on_success,
        options={"blob_ref": _BLOB_ID, "path": "blobs/a.csv", "schema": {"mode": "observed"}, **(options or {})},
        on_validation_failure=on_validation_failure,
    )
    state = CompositionState(
        sources={"main": source, **(other_sources or {})},
        nodes=nodes,
        edges=(),
        outputs=(OutputSpec(name="out", plugin="json", options={"path": "outputs/o.json"}, on_write_failure="discard"),),
        metadata=PipelineMetadata(),
        version=1,
    )
    digest = hashlib.sha256(content).hexdigest()
    metadata: Any = {
        "id": _BLOB_ID,
        "filename": "a.csv",
        "mime_type": "text/csv",
        "status": "ready",
        "content_hash": digest,
        "size_bytes": len(content),
    }
    blob = generation.ResolvedProofBlob(
        metadata=metadata, verified_prefix=content[: 8 * 1024], verified_content_hash=digest, total_size_bytes=len(content)
    )
    diagnostics = generation._compute_proof_diagnostics_for_source(
        state,
        source_name="main",
        source=source,
        blob_id=_BLOB_ID,
        blob_resolver=lambda _blob_id: blob,
        declared_input_type_budget=generation._DeclaredInputTypeProofBudget(),
    )
    assert tuple(found["code"] for found in diagnostics if found["severity"] == "blocking" and found["code"] != _MISMATCH) == also_blocks
    return [found for found in diagnostics if found["code"] == _MISMATCH]


def test_one_failing_row_is_refused_only_without_on_error() -> None:
    assert _found(_ONE_BAD_ROW, _gate(_FIRST_LETTER)) == [("the_gate", "blocking")]
    assert _found(_ONE_BAD_ROW, _gate(_FIRST_LETTER, on_error="discard")) == [("the_gate", "warning")]


def test_a_condition_that_holds_for_every_row_gives_no_finding() -> None:
    assert _found(_ONE_BAD_ROW, _gate("row['status'] == 'ok'")) == []


def test_with_on_error_every_row_of_the_whole_file_has_to_fail() -> None:
    by_value = "1 / (len(row['status']) - 2) > 0"
    assert _found(b"id,status\n1,ok\n2,ok\n", _gate(by_value, on_error="discard")) == [("the_gate", "blocking")]
    assert _found(_LONGER_THAN_THE_SAMPLE, _gate(by_value, on_error="discard")) == [("the_gate", "warning")]
    assert _found(_LONGER_THAN_THE_SAMPLE, _gate(by_value)) == [("the_gate", "blocking")]


@pytest.mark.parametrize(
    ("condition", "severity"),
    [
        ("row['id'] > 1", "blocking"),
        ("1 >= row['id']", "blocking"),
        ("row['id'] < -1", "blocking"),
        ("row.get('id') <= 1.5", "blocking"),
        ("0 < row['id'] < 9", "blocking"),
        ("row['id'] > 1 and row['status'] == 'ok'", "blocking"),
        ("(row['id'] > 1 or row['status'] == 'ok') and row['status'] != ''", "blocking"),
        ("row['status'] == 'ok' and row['id'] > 1", "warning"),
        ("'0' < row['id'] < 9", "warning"),
        ("row['status'][5] > 1", "warning"),
        ("row['id'] > row['status'][5]", "warning"),
        ("row['id'] == 1 or row['status'][5] == 'x'", "warning"),
        ("len(row['status']) / 0 > 1", "warning"),
    ],
)
def test_beyond_the_sample_only_a_condition_that_fails_for_any_text_is_refused(condition: str, severity: str) -> None:
    """All of them fail on each of the 101 rows; only a first comparison with a number fails whatever the text is."""
    assert _found(_LONGER_THAN_THE_SAMPLE, _gate(condition, on_error="discard")) == [("the_gate", severity)]


def test_beyond_the_sample_a_later_operand_may_never_be_evaluated() -> None:
    """Every sampled row goes on to the second operand and fails there; the row after them does not."""
    content = b"id,status\n" + b"1,ok\n" * 100 + b"2,ok\n"
    condition = "row['id'] == '2' or row['status'] > 1"
    assert _found(content, _gate(condition, on_error="discard")) == [("the_gate", "warning")]


def test_beyond_the_sample_every_row_has_to_reach_the_gate() -> None:
    numbers = "row['id'] > 1"
    copy = _transform("passthrough", {"schema": {"mode": "observed"}})
    queue = _node("joined", "queue", "joined")
    assert _found(_LONGER_THAN_THE_SAMPLE, copy, _gate(numbers, reads="after", on_error="discard")) == [("the_gate", "blocking")]
    assert _found(_LONGER_THAN_THE_SAMPLE, queue, _gate(numbers, reads="joined", on_error="discard"), on_success="joined") == [
        ("the_gate", "blocking")
    ]
    earlier = _gate("row['status'] == 'ok'", node_id="earlier", on_true="checked")
    assert _found(_LONGER_THAN_THE_SAMPLE, earlier, _gate(numbers, reads="checked", on_error="discard")) == [("the_gate", "warning")]


def test_beyond_the_sample_a_rejected_row_may_go_to_an_output() -> None:
    gate = _gate("row['id'] > 1", on_error="discard")
    assert _found(_LONGER_THAN_THE_SAMPLE, gate, on_validation_failure="out") == [("the_gate", "warning")]
    short_row = b"id,status\n3\n" + b"1,ok\n" * 101
    assert _found(short_row, gate) == [("the_gate", "blocking")]
    assert _found(short_row, gate, on_validation_failure="out") == [("the_gate", "warning")]


def test_beyond_the_sample_another_source_can_still_deliver_rows() -> None:
    other = {"second": SourceSpec(plugin="null", on_success="out", options={}, on_validation_failure="discard")}
    assert _found(_LONGER_THAN_THE_SAMPLE, _gate("row['id'] > 1", on_error="discard"), other_sources=other) == [("the_gate", "warning")]


@pytest.mark.parametrize(("guaranteed", "severity"), [([], "blocking"), (["id"], "warning")])
def test_a_copying_step_that_guarantees_no_field_copies_every_row(guaranteed: list[str], severity: str) -> None:
    copy = _transform("passthrough", {"schema": {"mode": "observed", "guaranteed_fields": guaranteed}})
    assert _found(b"id\n1\n", copy, _gate("row['id'] > 1", reads="after", on_error="discard")) == [("the_gate", severity)]


def test_with_on_error_another_source_can_still_deliver_rows() -> None:
    other = {"second": SourceSpec(plugin="null", on_success="out", options={}, on_validation_failure="discard")}
    assert _found(b"id\n1\n", _gate("row['id'] > 1", on_error="discard"), other_sources=other) == [("the_gate", "warning")]
    assert _found(b"id\n1\n", _gate("row['id'] > 1"), other_sources=other) == [("the_gate", "blocking")]


def test_with_on_error_an_earlier_gate_can_deliver_the_rows_another_way() -> None:
    earlier = _gate("row['id'] != ''", node_id="earlier", on_true="fork", on_false="out", fork_to=("out", "branch"))
    assert _found(b"id\n1\n", earlier, _gate("row['id'] > 1", reads="branch", on_error="discard")) == [("the_gate", "warning")]
    assert _found(b"id\n1\n", earlier, _gate("row['id'] > 1", reads="branch")) == [("the_gate", "blocking")]


def test_with_on_error_an_earlier_gate_that_sends_every_row_on_changes_nothing() -> None:
    later = _gate("row['id'] > 1", reads="checked", on_error="discard")
    assert _found(b"id\n1\n2\n", _gate("row['id'] != ''", node_id="earlier", on_true="checked"), later) == [("the_gate", "blocking")]
    assert _found(b"id\n1\n2\n", _gate("row['id'] == '1'", node_id="earlier", on_true="checked"), later) == [("the_gate", "warning")]


@pytest.mark.parametrize(
    ("condition", "on_true", "on_false", "severity"),
    [
        pytest.param("row['status'] != ''", "checked", "out", "warning", id="sent elsewhere by its own route"),
        pytest.param("row['status'] == ''", "out", "checked", "warning", id="sent elsewhere by the other route"),
        pytest.param("row['status'] == ''", "checked", "out", "blocking", id="sent on"),
        pytest.param("row['id'] != ''", "checked", "out", "blocking", id="every row sent on"),
        pytest.param("row['id'] != ''", "checked", "checked", "blocking", id="both routes lead on"),
    ],
)
def test_the_failing_row_has_to_pass_the_gates_before(condition: str, on_true: str, on_false: str, severity: str) -> None:
    earlier = _gate(condition, node_id="earlier", on_true=on_true, on_false=on_false)
    assert _found(_ONE_BAD_ROW, earlier, _gate(_FIRST_LETTER, reads="checked")) == [("the_gate", severity)]


def test_a_fork_to_one_branch_makes_no_copy() -> None:
    earlier = _gate("row['id'] != ''", node_id="earlier", on_true="fork", on_false="out", fork_to=("branch",))
    assert _found(b"id\n1\n", earlier, _gate("row['id'] > 1", reads="branch", on_error="discard")) == [("the_gate", "blocking")]


def test_rows_that_an_earlier_gate_loses_do_not_get_through_either() -> None:
    """The first gate fails on the row without a status, the second one on the row it hands on."""
    earlier = _gate(_FIRST_LETTER, node_id="earlier", on_true="checked", on_false="checked", on_error="discard")
    later = _gate("row['id'] > 1", reads="checked", on_error="discard")
    assert _found(b"id,status\n1,ok\n2,\n", earlier, later) == [("earlier", "blocking"), ("the_gate", "blocking")]
    assert _found(b"id,status\n1,ok\n2,\n", earlier) == [("earlier", "warning")]


def test_a_copy_that_passes_elsewhere_counts_only_for_the_gate_with_on_error() -> None:
    fork = _gate("row['id'] != ''", node_id="fork", on_true="fork", on_false="out", fork_to=("a", "b", "out"))
    ends_the_run = _gate("row['id'] > 1", node_id="ends_the_run", reads="a")
    loses_the_row = _gate("row['id'] > 1", node_id="loses_the_row", reads="b", on_error="discard")
    assert _found(b"id\n1\n", fork, loses_the_row) == [("loses_the_row", "warning")]
    assert _found(b"id\n1\n", fork, ends_the_run, loses_the_row) == [("ends_the_run", "blocking"), ("loses_the_row", "warning")]


def test_a_draft_whose_steps_go_round_in_a_circle_is_checked_to_its_end() -> None:
    queue = _node("round", "queue", "round")
    onward = _gate("row['id'] != ''", node_id="onward", reads="round", on_true="back", on_false="kept")
    back = _transform("passthrough", {"schema": {"mode": "observed"}}, reads="back", on_success="round")
    assert _found(b"id\n1\n", queue, onward, back, _gate("row['id'] > 1", reads="kept"), on_success="round") == [("the_gate", "warning")]


def test_a_step_hands_rows_only_to_its_own_connection() -> None:
    """A fork_to on a step that is no gate means nothing in the run."""
    copy = replace(_transform("passthrough", {"schema": {"mode": "observed"}}), fork_to=("joined",))
    earlier = _gate("row['id'] != ''", node_id="earlier", reads="after", on_true="out", on_false="joined")
    gate = _gate("row['id'] > 1", reads="joined", on_error="discard")
    assert _found(b"id\n1\n2\n", copy, earlier, _node("joined", "queue", "joined"), gate) == [("the_gate", "warning")]


@pytest.mark.parametrize(("sent_on", "severity"), [("row['id'] == ''", "warning"), ("row['id'] != ''", "blocking")])
def test_a_long_line_of_steps_is_followed_to_its_end(sent_on: str, severity: str) -> None:
    length = 340
    steps = [
        replace(_transform("passthrough", {"schema": {"mode": "observed"}}, reads=f"s{step}", on_success=f"s{step + 1}"), id=f"step_{step}")
        for step in range(length)
    ]
    earlier = _gate(sent_on, node_id="earlier", on_true="s0")
    assert _found(b"id\n1\n2\n", earlier, *steps, _gate("row['id'] > 1", reads=f"s{length}")) == [("the_gate", severity)]


def test_a_route_named_by_the_text_of_a_field_is_followed() -> None:
    earlier = _node("earlier", "gate", "rows", condition="row['id']", routes={"1": "checked", "2": "checked", "3": "out"})
    later = _gate(_FIRST_LETTER, reads="checked")
    assert _found(_ONE_BAD_ROW, earlier, later) == [("the_gate", "blocking")]
    assert _found(b"id,status\n1,ok\n3,\n", earlier, later) == [("the_gate", "warning")]


def test_a_later_sampled_row_that_does_arrive_is_enough() -> None:
    """The first failing row is kept away by the earlier gate, the second one is not."""
    content = b"id,status\n1,\n2,\n3,late\n"
    earlier = _gate("row['id'] != '1'", node_id="earlier", on_true="checked")
    (found,) = _diagnostics(content, earlier, _gate(_FIRST_LETTER, reads="checked"))
    assert (found["severity"], found["evidence_locator"]["sample_row_index"]) == ("blocking", 1)


def test_a_gate_before_that_could_grow_a_string_is_never_evaluated() -> None:
    earlier = _gate("row['id'] * 100000 != ''", node_id="earlier", on_true="checked")
    evaluated: list[str] = []
    original = generation.ExpressionParser.evaluate

    def evaluate(self: Any, context: Any) -> Any:
        evaluated.append(repr(self))
        return original(self, context)

    with patch.object(generation.ExpressionParser, "evaluate", evaluate):
        found = _found(
            _ONE_BAD_ROW,
            earlier,
            _gate(_FIRST_LETTER, reads="checked"),
            also_blocks=("gate_expression_unbounded_string_amplification",),
        )
    assert found == [("the_gate", "warning")]
    assert evaluated and not any("100000" in expression for expression in evaluated)


def test_the_failure_of_a_gate_before_is_reported_there_alone_as_certain() -> None:
    earlier = _gate("row['id'] > 1", node_id="earlier", on_true="checked", on_false="checked")
    assert _found(_ONE_BAD_ROW, earlier, _gate(_FIRST_LETTER, reads="checked")) == [("earlier", "blocking"), ("the_gate", "warning")]


@pytest.mark.parametrize(
    ("step", "severity"),
    [
        pytest.param(_transform("passthrough", {"schema": {"mode": "observed"}}), "blocking", id="passthrough"),
        pytest.param(
            _transform("passthrough", {"schema": {"mode": "fixed", "fields": ["id: str"]}}), "warning", id="passthrough that can reject"
        ),
        pytest.param(
            _transform(
                "value_transform", {"schema": {"mode": "observed"}, "operations": [{"target": "size", "expression": "len(row['id'])"}]}
            ),
            "warning",
            id="a step that computes",
        ),
    ],
)
def test_a_step_before_the_gate_that_can_keep_rows_back_leaves_a_warning(step: NodeSpec, severity: str) -> None:
    assert _found(_ONE_BAD_ROW, step, _gate(_FIRST_LETTER, reads="after")) == [("the_gate", severity)]


@pytest.mark.parametrize("spelling", ["order_status", "Order Status"])
def test_a_field_that_a_step_sets_anew_is_not_judged_by_its_value_in_the_file(spelling: str) -> None:
    step = _transform(
        "value_transform", {"schema": {"mode": "observed"}, "operations": [{"target": "order_status", "expression": "len(row['id'])"}]}
    )
    assert _found(b"id,Order Status\n1,ok\n", step, _gate(f"row['{spelling}'] > 1", reads="after")) == []


def test_a_queue_hands_on_the_rows_of_each_of_its_sources() -> None:
    other = {"second": SourceSpec(plugin="null", on_success="inbound", options={}, on_validation_failure="discard")}
    queue = _node("inbound", "queue", "inbound")
    gate = _gate(_FIRST_LETTER, reads="inbound")
    assert _found(_ONE_BAD_ROW, queue, gate, on_success="inbound", other_sources=other) == [("the_gate", "blocking")]
    # The other source feeds the queue all the same, but the failing row of this one is sent elsewhere.
    earlier = _gate("row['status'] != ''", node_id="earlier", on_true="inbound")
    assert _found(_ONE_BAD_ROW, earlier, queue, gate, other_sources=other) == [("the_gate", "warning")]


def test_gates_in_a_row_are_evaluated_once_more_to_follow_each_row() -> None:
    """Each gate hands every row on to the next and has a failing gate on its other route."""
    length = 12
    chain = [
        node
        for step in range(length)
        for node in (
            _gate(
                "row['status'] != ''",
                node_id=f"step_{step}",
                reads="rows" if step == 0 else f"c{step}",
                on_true=f"c{step + 1}",
                on_false=f"f{step}",
            ),
            _gate("row['id'] > 1", node_id=f"number_{step}", reads=f"f{step}"),
        )
    ]
    evaluations = 0
    original = generation.ExpressionParser.evaluate

    def evaluate(self: Any, context: Any) -> Any:
        nonlocal evaluations
        evaluations += 1
        return original(self, context)

    rows = 50
    with patch.object(generation.ExpressionParser, "evaluate", evaluate):
        found = _found(b"id,status\n" + b"1,ok\n" * rows, *chain, _gate("row['id'] != ''", node_id="last", reads=f"c{length}"))
    assert found == [(f"number_{step}", "warning") for step in range(length)]
    # One look at each of the 25 conditions, and one at each gate on the way of the row.
    assert evaluations <= rows * (len(chain) + 1 + length + 1)


def test_an_evaluation_that_ran_out_of_memory_here_is_not_certain_to_do_so_in_the_run() -> None:
    def out_of_memory(self: Any, node: Any) -> Any:
        raise MemoryError("simulated allocation failure")

    with patch.object(_ExpressionEvaluator, "visit", out_of_memory):
        (found,) = _diagnostics(_ONE_BAD_ROW, _gate(_FIRST_LETTER))
    assert found["severity"] == "warning"
    assert "simulated" not in found["message"]


def test_memory_that_runs_out_on_the_way_to_the_gate_does_not_end_the_check() -> None:
    earlier = _gate("row['id'] != ''", node_id="earlier", on_true="checked")
    original = generation.ExpressionParser.evaluate
    seen: list[int] = []

    def evaluate(self: Any, context: Any) -> Any:
        seen.append(1)
        if len(seen) > 6:  # three rows at each of the two gates, then the way of the failing row
            raise MemoryError
        return original(self, context)

    with patch.object(generation.ExpressionParser, "evaluate", evaluate):
        assert _found(_ONE_BAD_ROW, earlier, _gate(_FIRST_LETTER, reads="checked")) == [("the_gate", "warning")]
    assert len(seen) > 6


def test_a_text_source_over_a_csv_file_is_not_read_as_csv() -> None:
    assert _found(b"id,status\n1,ok\n", _gate("row['line'] != ''"), plugin="text", options={"column": "line"}) == []
    assert _found(b"id,status\n1,ok\n", _gate("row['id'] > 1"), plugin="text") == []


def test_a_source_that_cannot_read_the_file_gives_no_finding() -> None:
    assert _found(_ONE_BAD_ROW, _gate(_FIRST_LETTER), options={"field_mapping": {"absent": "x"}}) == []


def test_the_text_says_what_follows_for_the_run() -> None:
    (refused,) = _diagnostics(_ONE_BAD_ROW, _gate(_FIRST_LETTER))
    assert "has no on_error" in refused["message"] and "ends the whole run" in refused["message"]
    assert "on_error" in refused["suggested_repair"]
    (noted,) = _diagnostics(_ONE_BAD_ROW, _gate(_FIRST_LETTER, on_error="discard"))
    assert "does not stop the run" in noted["message"]
    (kept_back,) = _diagnostics(
        _ONE_BAD_ROW, _gate("row['status'] != ''", node_id="earlier", on_true="checked"), _gate(_FIRST_LETTER, reads="checked")
    )
    assert "does not stop the run" in kept_back["message"]


def test_the_text_offers_on_error_only_where_it_helps() -> None:
    (one_row,) = _diagnostics(_ONE_BAD_ROW, _gate(_FIRST_LETTER))
    assert "set the gate's on_error" in one_row["suggested_repair"]
    (every_row,) = _diagnostics(_ONE_BAD_ROW, _gate("row['id'] > 1"))
    assert "on_error" not in every_row["suggested_repair"]


def test_the_text_says_when_no_sampled_row_passed() -> None:
    (found,) = _diagnostics(_LONGER_THAN_THE_SAMPLE, _gate("1 / (len(row['status']) - 2) > 0", on_error="discard"))
    assert found["severity"] == "warning"
    assert "fails on every sampled row" in found["message"]


def test_the_type_to_declare_is_offered_for_the_name_in_the_run() -> None:
    (found,) = _diagnostics(
        b"id,Order Amount\n1,12\n", _gate("row['Order Amount'] > 1"), options={"field_mapping": {"order_amount": "amount"}}
    )
    assert "including amount: int" in found["suggested_repair"]


def test_no_type_is_offered_for_a_name_that_a_schema_cannot_declare() -> None:
    """A source that declares a name with a leading underscore refuses every row."""
    options = {"field_mapping": {"order_amount": "_amount"}}
    (found,) = _diagnostics(b"id,Order Amount\n1,12\n", _gate("row['_amount'] > 1"), options=options)
    assert "_amount: int" not in found["suggested_repair"] and "field_mapping" in found["suggested_repair"]


@pytest.mark.parametrize("condition", [_FIRST_LETTER, "row['id'] > 1", "row['statsu'] == 'ok'", "row.get('statsu') > 'a'"])
@pytest.mark.parametrize("on_error", [None, "discard"])
def test_no_text_quotes_a_row_or_calls_the_check_wrong(condition: str, on_error: str | None) -> None:
    (found,) = _diagnostics(b"id,status\n731942,sentinel\n4,\n", _gate(condition, on_error=on_error))
    text = f"{found['message']} {found['suggested_repair']}"
    assert "731942" not in text and "sentinel" not in text
    assert "tell the user" not in text.lower() and "cannot judge" not in text and "raw header" not in text
    assert len(found["message"]) <= 1000 and len(found["suggested_repair"]) <= 1000
