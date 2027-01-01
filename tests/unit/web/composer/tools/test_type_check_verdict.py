"""A step or output that needs a number and gets text is refused only when no row of the source can get past it.

The rows of a file that was read to its end are followed one by one. Of a
longer file every way that a row can take counts. All else is a warning.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.core.expression_parser import ExpressionEvaluationError, ExpressionParser
from elspeth.plugins.sources.csv_source import CSVSource
from elspeth.web.composer.csv_source_sample import sample_csv_source
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools import generation
from elspeth.web.composer.tools._generation_responses import ProofDiagnostic
from tests.fixtures.factories import make_context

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
    outputs: tuple[OutputSpec, ...] = (),
    main_last: bool = False,
    encoding: str = "utf-8",
    mapping: Mapping[str, str] | None = None,
) -> tuple[Mapping[str, Any], ...]:
    """Everything that the check says about a pipeline over ``content``."""
    source = SourceSpec(
        plugin=plugin,
        on_success=on_success,
        options={
            "blob_ref": _BLOB_ID,
            "path": "blobs/a.csv",
            "schema": {"mode": "observed"},
            "encoding": encoding,
            **({"field_mapping": mapping} if mapping else {}),
        },
        on_validation_failure=on_validation_failure,
    )
    schema = {"mode": "flexible", "fields": ["id: int"]} if typed_output else {"mode": "observed"}
    state = CompositionState(
        sources={**(other_sources or {}), "main": source} if main_last else {"main": source, **(other_sources or {})},
        nodes=nodes,
        edges=(),
        outputs=outputs
        or (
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
    for item in result.diagnostics:
        ProofDiagnostic.model_validate(item)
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
        probe = generation._GateProbe(str(gate.condition), generation._DeclaredInputTypeProofBudget())
        assert generation._gate_targets(gate, row, probe) is None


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


def _output(name: str, fields: list[str]) -> OutputSpec:
    schema = {"mode": "flexible", "fields": [f"{field}: int" for field in fields]} if fields else {"mode": "observed"}
    return OutputSpec(name=name, plugin="csv", options={"path": f"outputs/{name}.csv", "schema": schema}, on_write_failure="discard")


def _csv(to: str) -> SourceSpec:
    return SourceSpec(
        plugin="csv",
        on_success=to,
        options={"path": "blobs/a.csv", "blob_ref": _BLOB_ID, "schema": {"mode": "observed"}, "encoding": "utf-8"},
        on_validation_failure="discard",
    )


@pytest.mark.parametrize(
    ("mode", "field", "code"),
    [
        ("flexible", "amount: int", "csv_source_blob_header_mismatch"),
        ("fixed", "id: str", "csv_fixed_schema_omits_observed_columns"),
    ],
)
@pytest.mark.parametrize("main_last", [False, True])
def test_csv_schema_rejections_share_the_gate_verdict(mode: str, field: str, code: str, main_last: bool) -> None:
    other = _csv("rest")
    other = replace(other, options={**other.options, "schema": {"mode": mode, "fields": [field]}})
    for destination, severity in (("discard", "blocking"), ("rest", "warning")):
        result = _diagnostics(
            _FILE,
            _gate("row['id'] > 0", "out", "rest"),
            other_sources={"other": replace(other, on_validation_failure=destination)},
            main_last=main_last,
        )
        findings = {item["evidence_locator"]["source_name"]: item for item in result if item["severity"] != "info"}
        assert findings["other"]["code"] == code
        assert findings["other"]["severity"] == findings["main"]["severity"] == severity
        if destination == "discard":
            assert "discard" in findings["other"]["message"]
        else:
            assert "rejection output" in findings["other"]["message"] and "discard" not in findings["other"]["message"]


def test_discard_warning_explains_why_another_source_can_run() -> None:
    other = _csv("rest")
    fixed = replace(other, options={**other.options, "schema": {"mode": "fixed", "fields": ["id: str"]}})
    result = _diagnostics(_LONGER_THAN_THE_SAMPLE, on_success="out", other_sources={"fixed": fixed})
    (warning,) = [item for item in result if item["code"] == "csv_fixed_schema_omits_observed_columns"]
    assert warning["severity"] == "warning" and "Another source may still deliver rows" in warning["message"]


def test_a_source_that_cannot_start_still_blocks_a_second_source() -> None:
    other = _csv("rest")
    schema = {"mode": "flexible", "fields": ["amount: int"]}
    other = replace(other, options={**other.options, "schema": schema})
    wide, _ = _numbers(1023)  # With id and the missing declaration the unlocked contract would need 1,025 fields.
    for content, source in (
        (_FILE, replace(other, on_validation_failure="unknown")),
        (_FILE, replace(other, options={**other.options, "columns": ["id", "status"]})),
        (b"amount\n1\n", replace(other, options={**other.options, "field_mapping": {"amount": "cost"}})),
        (_FILE, replace(other, options={**other.options, "field_mapping": {"absent": "x"}})),
        (wide, other),
    ):
        result = _diagnostics(content, on_success="out", other_sources={"other": source})
        assert any(item["severity"] == "blocking" and item["evidence_locator"]["source_name"] == "other" for item in result)


def test_writing_rejected_rows_does_not_count_as_a_success() -> None:
    outputs = tuple(replace(_output(name, ["id"]), on_write_failure="rejected") for name in ("first", "second"))
    result = _diagnostics(_FILE, on_success="first", other_sources={"other": _csv("second")}, outputs=(*outputs, _output("rejected", [])))
    findings = [item for item in result if item["code"] in _CODES]
    assert len(findings) == 2
    for item in findings:
        assert item["severity"] == "blocking" and "success path" in item["message"]


@pytest.mark.parametrize(("records", "severity"), [(100, "blocking"), (101, "warning")])
def test_three_gates_require_complete_checks_of_all_three_sources(records: int, severity: str) -> None:
    # Two readers consume the first record as a header. Only the third reads it as data and can exceed 100 rows.
    third = _csv("third_rows")
    third = replace(third, options={**third.options, "columns": ["id", "status"]})
    gates = tuple(
        _gate("row['id'] > 0", "out", "rest", reads=connection, node_id=name)
        for connection, name in (("rows", "first_gate"), ("second_rows", "second_gate"), ("third_rows", "third_gate"))
    )
    result = _diagnostics(b"id,status\n" + b"1,ok\n" * (records - 1), *gates, other_sources={"second": _csv("second_rows"), "third": third})
    findings = [item for item in result if item["code"] == "gate_expression_type_mismatch_against_source_schema"]
    assert [item["evidence_locator"]["source_name"] for item in findings] == ["main", "second", "third"]
    assert [item["severity"] for item in findings] == [severity] * 3
    for item in findings:
        assert ("does not stop the run" in item["message"]) is (severity == "warning")
        assert ("the run cannot succeed" in item["message"]) is (severity == "blocking")
        if severity == "warning":
            reason = "sample" if item["evidence_locator"]["source_name"] == "third" else "Another source may still deliver rows"
            assert reason in item["message"] and "only one source" not in item["message"]


@pytest.mark.parametrize("main_last", [False, True])
@pytest.mark.parametrize("accept_one", [False, True])
def test_a_gate_and_a_typed_step_must_stop_both_sources(main_last: bool, accept_one: bool) -> None:
    split = _gate("row['status'] == 'ok'" if accept_one else "True", "checked", "rest")
    result = _diagnostics(
        _FILE,
        split,
        _typed("checked"),
        _gate("row['id'] > 0", "out", "rest", reads="other_rows", node_id="numeric"),
        other_sources={"other": _csv("other_rows")},
        main_last=main_last,
    )
    findings = [item for item in result if item["severity"] != "info"]
    assert {item["evidence_locator"]["node_id"] for item in findings} == {"numeric", "typed"}
    for item in findings:
        assert item["severity"] == ("warning" if accept_one else "blocking")
        assert ("the run cannot succeed" in item["message"]) is not accept_one
        assert ("does not stop the run" in item["message"]) is accept_one
        if accept_one:
            reason = "Another source" if item["evidence_locator"]["node_id"] == "numeric" else "Other rows may get through"
            assert reason in item["message"]


def test_a_later_work_limit_keeps_the_first_sources_type_finding_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(generation, "_DeclaredInputTypeProofBudget", partial(generation._DeclaredInputTypeProofBudget, 1))
    fixed = _csv("rest")
    fixed = replace(fixed, options={**fixed.options, "schema": {"mode": "fixed", "fields": ["id: str"]}})
    sources = {"fixed": fixed, "other": _csv("other_rows")}
    result = _diagnostics(_FILE, _typed(), _typed("other_rows", node_id="second"), other_sources=sources)
    (discard,) = [item for item in result if item["code"] == "csv_fixed_schema_omits_observed_columns"]
    assert "Another source may still deliver rows" in discard["message"] and "work limit" not in discard["message"]
    (finding,) = [item for item in result if item["code"] in _CODES]
    assert finding["evidence_locator"]["source_name"] == "main"
    assert finding["severity"] == "warning" and "does not stop the run" in finding["message"]
    assert "work limit" in finding["message"]
    assert any(item["code"] == "source_inspection_warning" and "work limit" in item["message"] for item in result)


@pytest.mark.parametrize("reverse", [False, True])
def test_unrelated_sources_spend_no_comparisons(monkeypatch: pytest.MonkeyPatch, reverse: bool) -> None:
    budget = generation._DeclaredInputTypeProofBudget(500)
    monkeypatch.setattr(generation, "_DeclaredInputTypeProofBudget", lambda: budget)
    content, names = _numbers(200)
    others = {f"side{i}": _csv("plain") for i in range(49)}
    convert = _step("convert", "rows", "converted", plugin="type_coerce", conversions=[{"field": name, "to": "int"} for name in names])
    nodes = (convert, _wide(names, "converted", "out"))
    outputs = (_output("out", ["id", *names] if reverse else [*names, "id"]), _output("plain", []))
    result = _diagnostics(
        content,
        *(nodes[::-1] if reverse else nodes),
        other_sources=others,
        main_last=not reverse,
        outputs=outputs[::-1] if reverse else outputs,
    )
    assert not any(item["evidence_locator"]["source"] == "pipeline" for item in result)
    # 401 comparisons plus the walks through the two steps.
    assert 400 < 500 - budget.checks_remaining < 450
    assert [
        (item["severity"], item["evidence_locator"]["field"], item["evidence_locator"]["source_name"])
        for item in result
        if item["code"] in _CODES
    ] == [("warning", "id", "main")]


def test_reordering_fields_does_not_change_which_details_fit() -> None:
    content, names = _numbers(20)

    def fields(order: list[str]) -> set[str]:
        result = _diagnostics(content, _wide(order, "rows", "out"))
        return {item["evidence_locator"]["field"] for item in result if item["severity"] == "blocking"}

    assert len(fields(names)) == 16
    assert fields(names) == fields(names[::-1])


@pytest.mark.parametrize("branches", [2, 18])
def test_every_blocking_step_and_output_is_listed(branches: int) -> None:
    content, names = _numbers(17)
    targets = [f"dest{i}" for i in range(branches - 1)]
    split = _gate("True", "fork", "fork", fork_to=("wide_in", *targets))
    outputs = (_output("plain", []), *(_output(name, ["id"]) for name in targets))
    result = _diagnostics(content, split, _wide(names, "wide_in", "plain"), outputs=outputs)
    found = [item for item in result if item["code"] in _CODES]
    assert [item["severity"] for item in found] == ["blocking"] * max(16, branches)
    assert {item["evidence_locator"]["output_name"] for item in found if "output_name" in item["evidence_locator"]} == set(targets)
    assert found[0]["evidence_locator"]["node_id"] == "wide"
    assert found[-1]["message"].endswith(f"not listed: {17 + len(targets) - len(found)}.")


def test_only_an_unsafe_cut_skips_the_header(tmp_path: Path) -> None:
    full = ("aé\n" + "x" * 8188 + "\n").encode("punycode")
    result = _diagnostics(full, encoding="punycode", mapping={"aé": "z"}, on_success="out")
    assert [(item["code"], item["severity"]) for item in result] == [("source_inspection_warning", "info")]
    assert "header was not checked" in result[0]["message"]
    for encoding, data in (("punycode", "aé\nx\n".encode("punycode")), ("idna", b"x\na")):
        refused = _diagnostics(data, encoding=encoding, mapping={"missing": "z"}, on_success="out")
        assert [item["code"] for item in refused if item["severity"] == "blocking"] == ["csv_source_field_resolution_error"]
        path = tmp_path / "source.csv"
        path.write_bytes(data)
        reader = CSVSource(
            {
                "path": str(path),
                "encoding": encoding,
                "field_mapping": {"missing": "z"},
                "schema": {"mode": "observed"},
                "on_validation_failure": "discard",
            }
        )
        try:
            with pytest.raises(ValueError, match="field_mapping"):
                list(reader.load(make_context()))
        finally:
            reader.close()


def test_a_queue_cycle_has_the_same_warning_in_both_orders() -> None:
    nodes = (
        _node("rows", "queue", "rows"),
        _gate("row['id'] == 'b'", "rows", "kept", node_id="a"),
        _gate("row['id'] > 0", "out", "rest", reads="kept", node_id="b"),
    )
    for order in (nodes, nodes[::-1]):
        result = _diagnostics(b"id\na\n", *order)
        assert [(item["evidence_locator"]["node_id"], item["severity"]) for item in result] == [("b", "warning")]


def test_identical_sources_share_gate_samples() -> None:
    evaluate = ExpressionParser.evaluate
    with patch.object(ExpressionParser, "evaluate", autospec=True, side_effect=evaluate) as calls:
        result = _diagnostics(
            _FILE, _node("rows", "queue", "rows"), _gate("row['id'] > 0", "out", "rest"), other_sources={"second": _csv("rows")}
        )
    assert [(item["evidence_locator"]["source_name"], item["severity"]) for item in result if item["severity"] != "info"] == [
        ("main", "warning"),
        ("second", "warning"),
    ]
    assert calls.call_count == 2


def test_a_shared_blob_keeps_distinct_readers_and_one_probe_per_configuration() -> None:
    remapped = replace(_csv("rows"), options={**_csv("rows").options, "field_mapping": {"id": "number"}})
    nodes = (_node("rows", "queue", "rows"), _step("one", "rows", "next"), _step("two", "next", "out"))
    with patch.object(generation, "_probe_written_field_types", wraps=generation._probe_written_field_types) as probes:
        result = _diagnostics(_FILE, *nodes, other_sources={"second": remapped}, typed_output=True)
    assert [item["evidence_locator"]["source_name"] for item in result if item["code"] in _CODES] == ["main"]
    assert probes.call_count == 1


def test_routing_uses_the_sampled_gate_result() -> None:
    with patch.object(ExpressionParser, "evaluate", autospec=True, side_effect=ExpressionParser.evaluate) as calls:
        result = _found(_FILE, _gate("row['id'] != ''", "typed_in", "rest"), _typed("typed_in"))
    assert result == [("typed", "blocking")]
    assert calls.call_count == 2


def test_a_long_chain_of_ordinary_gates_is_checked_to_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    budget = generation._DeclaredInputTypeProofBudget()
    monkeypatch.setattr(generation, "_DeclaredInputTypeProofBudget", lambda: budget)
    gates = tuple(
        _gate("row['id'] != ''", "out" if i == 499 else f"c{i + 1}", "rest", node_id=f"g{i}", reads="rows" if not i else f"c{i}")
        for i in range(500)
    )
    result = _diagnostics(b"id\n" + b"x\n" * 100, *gates, typed_output=True)
    assert [(item["code"], item["severity"]) for item in result] == [(_CODES[1], "blocking")]
    assert 0 < budget.checks_remaining < 12500


@pytest.mark.parametrize("phase", ["sample", "field", "verdict"])
def test_partial_walk_never_gives_a_verdict(monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    # An interrupted gate sample, a long path to a typed input, or many rows through a short path.
    monkeypatch.setattr(generation, "_DeclaredInputTypeProofBudget", partial(generation._DeclaredInputTypeProofBudget, 4))
    nodes: tuple[NodeSpec, ...]
    if phase == "sample":
        nodes = (_gate("row['id'] > 0", "out", "rest"),)
    else:
        copies = 40 if phase == "field" else 2
        nodes = (*(_step(f"step{i}", "rows" if not i else f"c{i}", f"c{i + 1}") for i in range(copies)), _typed(f"c{copies}"))
    result = _diagnostics(b"id\nx\n" if phase == "field" else b"id\n" + b"x\n" * 100, *nodes)
    assert all(item["severity"] == "info" for item in result)
    (notice,) = [item for item in result if item["evidence_locator"]["source"] == "pipeline"]
    assert "not checked" in notice["message"]


def test_rejected_rows_do_not_suggest_an_ordinary_output() -> None:
    for content in (b"id\na\nb,c\n", _LONGER_THAN_THE_SAMPLE):
        result = _diagnostics(content, _typed(), on_validation_failure="rest")
        (item,) = [finding for finding in result if finding["code"] in _CODES]
        assert item["severity"] == "warning"
        assert "rejection output" in item["message"] and "Other rows may get through" not in item["message"]


def test_last_comparison_and_first_omission_are_distinct() -> None:
    # Twenty-five independent outputs, each with a thousand matching names.
    content, names = _numbers(1000)
    others = {f"input{i}": _csv(f"out{i}") for i in range(24)}
    outputs = tuple(_output(f"out{i}", names) for i in range(24))
    for extra in (False, True):
        result = _diagnostics(
            content, on_success="last", other_sources=others, outputs=(*outputs, _output("last", [*names, "id"] if extra else names))
        )
        notices = [item for item in result if item["evidence_locator"]["source"] == "pipeline"]
        assert len(notices) == int(extra)
        if not extra:
            listed = [item for item in result if item["code"] in _CODES]
            # No source gets a row through, so every output that refuses is named once.
            assert len(listed) == 25 and listed[-1]["message"].endswith("not listed: 24975.")
            assert {item["severity"] for item in listed} == {"blocking"}


def test_repeated_field_walks_charge_each_step_once(monkeypatch: pytest.MonkeyPatch) -> None:
    budget = generation._DeclaredInputTypeProofBudget(500)
    monkeypatch.setattr(generation, "_DeclaredInputTypeProofBudget", lambda: budget)
    content, names = _numbers(16)
    nodes = tuple(replace(_wide(names, "rows" if not i else f"c{i}", f"c{i + 1}" if i < 24 else "out"), id=f"wide{i}") for i in range(25))
    result = _diagnostics(content, *nodes)
    assert len([item for item in result if item["severity"] == "blocking"]) == 25
    assert 400 < 500 - budget.checks_remaining <= 450


def test_output_only_exhaustion_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(generation, "_DeclaredInputTypeProofBudget", partial(generation._DeclaredInputTypeProofBudget, 2))
    content, names = _numbers(3)
    result = _diagnostics(content, on_success="out", outputs=(_output("out", names),))
    assert [
        (item["code"], item["severity"], item["evidence_locator"]["source"])
        for item in result
        if item["severity"] != "info" or item["evidence_locator"]["source"] == "pipeline"
    ] == [("source_inspection_warning", "info", "pipeline")]


@pytest.mark.parametrize(("steps", "width"), [(25, 400), (100, 100), (500, 40)])
def test_each_step_is_checked_even_in_reverse_order(steps: int, width: int) -> None:
    content, names = _numbers(width)
    nodes = tuple(
        replace(_wide(names, "rows" if not i else f"c{i}", f"c{i + 1}" if i < steps - 1 else "out"), id=f"wide{i}") for i in range(steps)
    )
    result = _diagnostics(content, *reversed(nodes))
    assert not any(item["evidence_locator"]["source"] == "pipeline" for item in result)
    assert {item["evidence_locator"]["node_id"] for item in result if item["severity"] == "blocking"} == {node.id for node in nodes}
