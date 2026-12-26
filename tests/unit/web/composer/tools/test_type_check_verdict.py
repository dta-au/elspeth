"""A step or output that needs a number and gets text is refused only when no row of the source can get past it.

The rows of a file that was read to its end are followed one by one. Of a
longer file every way that a row can take counts. All else is a warning.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.core.expression_parser import ExpressionEvaluationError, ExpressionParser
from elspeth.web.composer.csv_source_sample import sample_csv_source
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools import generation

_BLOB_ID = "11111111-1111-4111-8111-111111111111"
_CODES = ("aggregation_numeric_value_field_type_mismatch_against_source_schema", "declared_input_type_mismatch_against_source_schema")
_FILE = b"id,status\n1,ok\n2,late\n"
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


def _gate(condition: str, on_true: str, on_false: str, *, reads: str = "rows", node_id: str = "gate", **fields: Any) -> NodeSpec:
    routes = {"true": on_true, "false": on_false}
    return _node(node_id, "gate", reads, condition=condition, routes=routes, **{"on_error": "discard", **fields})


def _step(node_id: str, reads: str, to: str, *, plugin: str = "passthrough", **options: Any) -> NodeSpec:
    return _node(
        node_id, "transform", reads, plugin=plugin, on_success=to, on_error="discard", options={"schema": {"mode": "observed"}, **options}
    )


def _typed(reads: str = "rows", *, node_id: str = "typed", to: str = "out") -> NodeSpec:
    return _step(node_id, reads, to, schema={"mode": "flexible", "fields": ["id: int"]})


def _found(
    content: bytes,
    *nodes: NodeSpec,
    other_sources: Mapping[str, SourceSpec] | None = None,
    on_validation_failure: str = "discard",
    typed_output: bool = False,
    plugin: str = "csv",
    on_success: str = "rows",
    filename: str = "a.csv",
) -> list[tuple[str, str]]:
    """``(step or output, severity)`` of each type finding over ``content``."""
    found = []
    for finding in _diagnostics(
        content,
        *nodes,
        other_sources=other_sources,
        on_validation_failure=on_validation_failure,
        typed_output=typed_output,
        plugin=plugin,
        on_success=on_success,
        filename=filename,
    ):
        if finding["code"] in _CODES:
            locator = finding["evidence_locator"]
            blocks = finding["severity"] == "blocking"
            assert ("the run cannot succeed" in finding["message"]) is blocks
            assert ("does not stop the run" in finding["message"]) is not blocks
            found.append((locator["output_name"] if "output_name" in locator else locator["node_id"], finding["severity"]))
        else:
            assert finding["severity"] != "blocking", finding
    return found


def _diagnostics(
    content: bytes,
    *nodes: NodeSpec,
    other_sources: Mapping[str, SourceSpec] | None = None,
    on_validation_failure: str = "discard",
    typed_output: bool = False,
    plugin: str = "csv",
    on_success: str = "rows",
    filename: str = "a.csv",
) -> tuple[Mapping[str, Any], ...]:
    """Everything that the check says about a pipeline over ``content``."""
    source = SourceSpec(
        plugin=plugin,
        on_success=on_success,
        options={"blob_ref": _BLOB_ID, "path": "blobs/a.csv", "schema": {"mode": "observed"}},
        on_validation_failure=on_validation_failure,
    )
    schema = {"mode": "flexible", "fields": ["id: int"]} if typed_output else {"mode": "observed"}
    state = CompositionState(
        sources={"main": source, **(other_sources or {})},
        nodes=nodes,
        edges=(),
        outputs=(
            OutputSpec(name="out", plugin="json", options={"path": "outputs/o.json", "schema": schema}, on_write_failure="discard"),
            OutputSpec(name="rest", plugin="json", options={"path": "outputs/r.json"}, on_write_failure="discard"),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )
    digest = hashlib.sha256(content).hexdigest()
    metadata: Any = {
        "id": _BLOB_ID,
        "filename": filename,
        "mime_type": "text/csv",
        "status": "ready",
        "content_hash": digest,
        "size_bytes": len(content),
    }
    blob = generation.ResolvedProofBlob(
        metadata=metadata, verified_prefix=content[: 8 * 1024], verified_content_hash=digest, total_size_bytes=len(content)
    )
    result = generation.compute_proof_diagnostics(state, context=generation._AuthoritativeProofContext(resolve=lambda _: blob))
    assert isinstance(result, generation.ProofEvaluated)
    return result.diagnostics


@pytest.mark.parametrize("content", [_FILE, _LONGER_THAN_THE_SAMPLE])
def test_a_step_that_every_row_reaches_is_refused(content: bytes) -> None:
    assert _found(content, _typed()) == [("typed", "blocking")]


def test_a_second_source_may_deliver_its_rows() -> None:
    other = SourceSpec(plugin="text", on_success="rest", options={"path": "blobs/b.txt"}, on_validation_failure="discard")
    assert _found(_FILE, _typed(), other_sources={"other": other}) == [("typed", "warning")]


@pytest.mark.parametrize(("content", "severity"), [(_FILE, "blocking"), (_LONGER_THAN_THE_SAMPLE, "warning")])
def test_a_later_row_that_the_source_refuses_may_go_to_an_output(content: bytes, severity: str) -> None:
    assert _found(content, _typed(), on_validation_failure="rest") == [("typed", severity)]


def test_a_file_without_rows_fails_no_row() -> None:
    assert _found(b"id,status\n", _typed()) == []


@pytest.mark.parametrize(("content", "severity"), [(_FILE, "blocking"), (_LONGER_THAN_THE_SAMPLE, "warning")])
def test_a_gate_may_send_a_later_row_another_way(content: bytes, severity: str) -> None:
    assert _found(content, _gate("row['id'] != ''", "to_typed", "rest"), _typed("to_typed")) == [("typed", severity)]


def test_one_row_that_goes_another_way_is_enough() -> None:
    assert _found(_FILE, _gate("row['status'] == 'ok'", "to_typed", "rest"), _typed("to_typed")) == [("typed", "warning")]


def test_the_rows_are_followed_through_two_gates() -> None:
    gates = (_gate("row['id'] != ''", "next", "rest"), _gate("row['status'] != ''", "to_typed", "rest", reads="next", node_id="second"))
    assert _found(_FILE, *gates, _typed("to_typed")) == [("typed", "blocking")]


def test_a_row_is_followed_through_a_copy() -> None:
    nodes = (_step("copy", "rows", "copied"), _gate("row['id'] != ''", "to_typed", "rest", reads="copied"), _typed("to_typed"))
    assert _found(_FILE, *nodes) == [("typed", "blocking")]


@pytest.mark.parametrize("content", [_FILE, _LONGER_THAN_THE_SAMPLE])
def test_a_batch_step_and_a_declared_number_can_stop_all_rows_together(content: bytes) -> None:
    batch = _node(
        "stats",
        "aggregation",
        "right",
        plugin="batch_stats",
        on_success="rest",
        on_error="discard",
        options={"schema": {"mode": "observed"}, "value_field": "id"},
    )
    gate = _gate("row['status'] == 'ok'", "left", "right")
    assert _found(content, gate, _typed("left"), batch) == [("stats", "blocking"), ("typed", "blocking")]
    assert _found(content, gate, _step("copy", "left", "out"), batch) == [("stats", "warning")]


@pytest.mark.parametrize("kind", ["coalesce", "row_union"])
def test_a_join_leads_the_rows_of_its_branches_on(kind: str) -> None:
    fork = _gate("True", "fork", "fork", fork_to=("a", "b"))
    copies = (_step("copy_a", "a", "a_out"), _step("copy_b", "b", "b_out"))
    fields: dict[str, Any] = {"branches": {"a": "a_out", "b": "b_out"}}
    fields |= {"policy": "require_all", "merge": "union"} if kind == "coalesce" else {"on_success": "joined"}
    join = _node("joined", kind, "a_out", **fields)
    assert _found(_LONGER_THAN_THE_SAMPLE, fork, *copies, join, _typed("joined")) == [("typed", "blocking")]


def test_two_steps_can_stop_all_rows_together() -> None:
    nodes = (_gate("row['status'] == 'ok'", "left", "right"), _typed("left"), _typed("right", node_id="typed_too"))
    assert _found(_LONGER_THAN_THE_SAMPLE, *nodes) == [("typed", "blocking"), ("typed_too", "blocking")]
    assert _found(_LONGER_THAN_THE_SAMPLE, *nodes[:2], _step("copy", "right", "rest")) == [("typed", "warning")]


@pytest.mark.parametrize("content", [_FILE, _LONGER_THAN_THE_SAMPLE])
def test_a_step_and_an_output_can_stop_all_rows_together(content: bytes) -> None:
    fork = _gate("True", "fork", "fork", fork_to=("left", "out"))
    assert _found(content, fork, _typed("left", to="rest"), typed_output=True) == [("typed", "blocking"), ("out", "blocking")]
    assert _found(content, fork, _typed("left", to="rest")) == [("typed", "warning")]


def test_an_output_is_named_by_its_name() -> None:
    assert _found(_FILE, on_success="out", typed_output=True) == [("out", "blocking")]


def test_a_row_that_fails_the_condition_of_a_gate_ends_there() -> None:
    fails_on_the_late_row = _gate("1 / (len(row['status']) - 4) < 0", "to_typed", "rest")
    assert _found(_FILE, fails_on_the_late_row, _typed("to_typed")) == [("typed", "blocking")]


@pytest.mark.parametrize("error", [MemoryError(), ExpressionEvaluationError("withheld", kind="unexpected_error")])
def test_a_failure_that_the_run_may_not_repeat_leaves_every_way_open(error: Exception) -> None:
    gate = _gate("row['id'] != ''", "to_typed", "rest")
    source = SourceSpec(
        plugin="csv", on_success="rows", options={"path": "a.csv", "schema": {"mode": "observed"}}, on_validation_failure="discard"
    )
    row = sample_csv_source(source, content=_FILE, total_size_bytes=len(_FILE)).rows[0]
    with patch.object(ExpressionParser, "evaluate", side_effect=error):
        assert generation._gate_targets(gate, row, ExpressionParser(str(gate.condition))) is None


_ADDS_A_FIELD = _step("between", "rows", "next", plugin="value_transform", operations=[{"target": "size", "expression": "1"}])


def test_a_step_that_keeps_every_row_leads_all_of_them_on() -> None:
    assert _found(_LONGER_THAN_THE_SAMPLE, _ADDS_A_FIELD, _typed("next")) == [("typed", "blocking")]


def test_a_gate_behind_a_step_that_changes_rows_may_send_them_anywhere() -> None:
    assert _found(_FILE, _ADDS_A_FIELD, _gate("row['id'] != ''", "to_typed", "rest", reads="next"), _typed("to_typed")) == [
        ("typed", "warning")
    ]


def test_the_result_of_a_batch_step_is_no_row_of_the_source() -> None:
    fork = _gate("True", "fork", "fork", fork_to=("left", "right"))
    top = _node(
        "top",
        "aggregation",
        "right",
        plugin="batch_top_k",
        on_success="waiting",
        on_error="discard",
        options={"schema": {"mode": "observed"}, "field": "status"},
    )
    queue = _node("waiting", "queue", "waiting")
    assert _found(_FILE, fork, _step("copy", "left", "waiting"), top, queue, _typed("waiting")) == [("typed", "warning")]


def test_a_queue_leads_its_rows_on() -> None:
    queue = _node("waiting", "queue", "waiting")
    assert _found(_LONGER_THAN_THE_SAMPLE, _step("copy", "rows", "waiting"), queue, _typed("waiting")) == [("typed", "blocking")]


def test_a_circle_of_steps_ends_the_search() -> None:
    nodes = (_gate("row['id'] != ''", "left", "right"), _typed("left"), _gate("True", "right", "right", reads="right", node_id="again"))
    assert _found(_LONGER_THAN_THE_SAMPLE, *nodes) == [("typed", "blocking")]


@pytest.mark.parametrize(
    ("filename", "content"),
    [("a.csv", b"id,ID\n3,4\n5\n"), ("a.json", b"[{"), ("a.jsonl", b"{}\n1\n"), ("a.txt", b"id\n3\n")],
)
def test_a_text_source_reads_lines_whatever_the_file_is_called(filename: str, content: bytes) -> None:
    assert _diagnostics(content, _typed(), plugin="text", filename=filename) == ()


@pytest.mark.parametrize("condition", ["row['status']", "len(row['status'])"])
def test_a_row_whose_result_names_no_route_ends_at_the_gate(condition: str) -> None:
    gate = replace(_gate(condition, "to_typed", "rest"), routes={"ok": "to_typed", "never": "rest"})
    assert _found(_FILE, gate, _typed("to_typed")) == [("typed", "blocking")]


def test_each_label_leads_to_its_own_route() -> None:
    gate = replace(_gate("row['status']", "", ""), routes={"ok": "left", "late": "right"})
    assert _found(_FILE, gate, _typed("left"), _step("copy", "right", "rest")) == [("typed", "warning")]
    assert _found(_FILE, replace(gate, routes={"never": "right", "ok": "left"}), _typed("left"), _step("copy", "right", "rest")) == [
        ("typed", "blocking")
    ]


@pytest.mark.parametrize("content", [_FILE, _LONGER_THAN_THE_SAMPLE])
@pytest.mark.parametrize(("condition", "severity"), [("True", "blocking"), ("False", "warning"), ("row['id'] != 'none'", None)])
def test_a_constant_condition_sends_each_row_the_same_way(content: bytes, condition: str, severity: str | None) -> None:
    unknown = "blocking" if content == _FILE else "warning"
    assert _found(content, _gate(condition, "to_typed", "rest"), _typed("to_typed")) == [("typed", severity or unknown)]


def _numbers(count: int) -> tuple[bytes, list[str]]:
    names = [f"f{number}" for number in range(count)]
    return ("id," + ",".join(names) + "\n" + "x," + ",".join("5" for _ in names) + "\n").encode(), names


def _wide(names: list[str], reads: str, to: str) -> NodeSpec:
    return _step("wide", reads, to, schema={"mode": "flexible", "fields": [f"{name}: int" for name in names]})


@pytest.mark.parametrize(("condition", "severity"), [("row['f0'] == 'never'", "warning"), ("row['f0'] != 'never'", "blocking")])
def test_the_list_is_short_and_says_how_much_it_leaves_out(condition: str, severity: str) -> None:
    content, names = _numbers(generation._MAX_LISTED_TYPE_FINDINGS + 3)
    nodes = (_gate(condition, "to_wide", "rest"), _wide(names, "to_wide", "out"))
    assert _found(content, *nodes) == [("wide", severity)] * generation._MAX_LISTED_TYPE_FINDINGS
    messages = [finding["message"] for finding in _diagnostics(content, *nodes) if finding["code"] in _CODES]
    assert [message.endswith(" Further findings of this kind, not listed: 3.") for message in messages] == [False] * 15 + [True]


def test_what_refuses_the_pipeline_is_listed_before_what_may_not_happen() -> None:
    content, names = _numbers(generation._MAX_LISTED_TYPE_FINDINGS)
    nodes = (
        _gate("True", "fork", "fork", fork_to=("a", "b")),
        _step("convert", "a", "both", plugin="type_coerce", conversions=[{"field": name, "to": "int"} for name in names]),
        _step("copy", "b", "both"),
        _node("both", "queue", "both"),
        _wide(names, "both", "next"),
        _typed("next"),
    )
    assert _found(content, *nodes) == [("wide", "warning")] * (len(names) - 1) + [("typed", "blocking")]


@pytest.mark.parametrize(("limit", "complete"), [(2, False), (3, True)])
def test_a_check_that_stops_at_its_limit_says_so_and_refuses_nothing_for_it(
    monkeypatch: pytest.MonkeyPatch, limit: int, complete: bool
) -> None:
    monkeypatch.setattr(generation, "_DeclaredInputTypeProofBudget", partial(generation._DeclaredInputTypeProofBudget, limit))
    content, names = _numbers(3)
    convert = _step("convert", "rows", "next", plugin="type_coerce", conversions=[{"field": name, "to": "int"} for name in names])
    diagnostics = _diagnostics(content, convert, _wide(names, "next", "out"))
    assert not [finding for finding in diagnostics if finding["severity"] == "blocking"]
    stopped = [finding for finding in diagnostics if finding["evidence_locator"]["source"] == "pipeline"]
    assert [(finding["code"], finding["severity"]) for finding in stopped] == ([] if complete else [("source_inspection_warning", "info")])
