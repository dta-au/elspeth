"""A gate condition blocks only when its failure leaves no way through the pipeline."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from elspeth.core.expression_parser import ExpressionParser, _ExpressionEvaluator
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.composer.csv_source_sample import sample_csv_source
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools import generation
from elspeth.web.composer.tools._generation_responses import ProofDiagnostic
from tests.helpers.source_proof import checked_source_proof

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
    on_error: str = "discard",
    on_true: str = "out",
    on_false: str = "out",
    fork_to: tuple[str, ...] | None = None,
) -> NodeSpec:
    return _node(
        node_id, "gate", reads, condition=condition, routes={"true": on_true, "false": on_false}, on_error=on_error, fork_to=fork_to
    )


def _transform(plugin: str, options: Mapping[str, Any], *, reads: str = "rows", on_success: str = "after") -> NodeSpec:
    return _node("the_step", "transform", reads, plugin=plugin, on_success=on_success, on_error="discard", options=options)


def _converted(field: str, to: str, *, guaranteed: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"schema": {"mode": "observed", "guaranteed_fields": list(guaranteed)}, "conversions": [{"field": field, "to": to}]}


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
    state, blob = _source_and_blob(
        content,
        *nodes,
        on_success=on_success,
        options=options,
        plugin=plugin,
        other_sources=other_sources,
        on_validation_failure=on_validation_failure,
    )
    diagnostics = _request(state, blob)
    assert tuple(found["code"] for found in diagnostics if found["severity"] == "blocking" and found["code"] != _MISMATCH) == also_blocks
    return [found for found in diagnostics if found["code"] == _MISMATCH]


def _source_and_blob(
    content: bytes,
    *nodes: NodeSpec,
    on_success: str = "rows",
    options: Mapping[str, Any] | None = None,
    plugin: str = "csv",
    other_sources: Mapping[str, SourceSpec] | None = None,
    on_validation_failure: str = "discard",
) -> tuple[CompositionState, generation.ResolvedProofBlob]:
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
    return state, blob


def _request(state: CompositionState, blob: generation.ResolvedProofBlob) -> tuple[Mapping[str, Any], ...]:
    result = checked_source_proof(state, context=generation._AuthoritativeProofContext(resolve=lambda _: blob))
    assert isinstance(result, generation.ProofEvaluated)
    return result.diagnostics


@pytest.mark.parametrize("condition, expected", [("row['amount'] == '5'", []), ("row['amount'] > 1", ["blocking"] * 8)])
def test_each_transform_is_built_once_per_request(condition: str, expected: list[str]) -> None:
    nodes: list[NodeSpec] = []
    for i in range(8):
        step = _transform(
            "value_transform",
            {
                "schema": {"mode": "observed"},
                "operations": [{"target": "size", "expression": f"len(row['status']) + {i}"}],
            },
            reads="rows" if i == 0 else f"next{i}",
            on_success=f"check{i}",
        )
        nodes.extend(
            (
                replace(step, id=f"step{i}"),
                _gate(condition, node_id=f"gate{i}", reads=f"check{i}", on_true=f"next{i + 1}" if i < 7 else "out"),
            )
        )
    state, blob = _source_and_blob(b"amount,status\n5,ok\n", *nodes)
    manager = get_shared_plugin_manager()
    with (
        patch.object(manager, "create_transform", wraps=manager.create_transform) as create,
        patch.object(generation, "sample_csv_source", wraps=sample_csv_source) as sample,
    ):
        diagnostics = _request(state, blob)
    sample.assert_called_once()
    assert [d["severity"] for d in diagnostics if d["code"] == _MISMATCH] == expected
    expressions = [call.args[1]["operations"][0]["expression"] for call in create.call_args_list]
    assert sorted(expressions) == [f"len(row['status']) + {i}" for i in range(8)]


@pytest.mark.parametrize("zero", ["0", "-0"])
@pytest.mark.parametrize("operator", ["/", "//", "%"])
def test_constant_zero_divisor_is_reported_in_evaluation_order(operator: str, zero: str) -> None:
    (first,) = _diagnostics(_ONE_BAD_ROW, _gate(f"1 {operator} {zero} == row['id'] + 1"))
    assert first["severity"] == "blocking" and first["evidence_locator"]["field"] is None
    assert "divides by zero" in first["message"] and "id: int" not in first["suggested_repair"]
    (second,) = _diagnostics(_ONE_BAD_ROW, _gate(f"row['id'] + 1 == 1 {operator} {zero}"))
    assert second["severity"] == "blocking" and second["evidence_locator"]["field"] == "id"
    assert "including id: int" in second["suggested_repair"]


def test_rewritten_text_failure_warns_without_sampling() -> None:
    step = _transform("type_coerce", _converted("amount", "str"))
    with patch.object(ExpressionParser, "evaluate", autospec=True) as evaluate:
        (found,) = _diagnostics(b"amount\n5\n", step, _gate("row['amount'] + 1 > 0", reads="after"))
    evaluate.assert_not_called()
    # No sampled row failed, so the evidence names none.
    assert found["severity"] == "warning" and "sample_row_index" not in found["evidence_locator"]
    assert "does not stop the run" in found["message"]


_REPEATS = "gate_expression_unbounded_string_amplification"


def test_the_refusal_of_repeated_text_names_no_field_to_declare_as_a_number() -> None:
    state, blob = _source_and_blob(b"amount,status\n5,ok\n", _gate("len(row['status']) == 2 and row['amount'] * 2 == '55'"))
    with patch.object(ExpressionParser, "evaluate", autospec=True) as evaluate:
        (found,) = [d for d in _request(state, blob) if d["severity"] != "info"]
    evaluate.assert_not_called()
    assert (found["code"], found["severity"]) == (_REPEATS, "blocking")
    assert "type_coerce" in found["suggested_repair"] and "status" not in found["suggested_repair"]


def test_repeated_text_is_refused_only_where_the_field_is_the_unchanged_text_of_the_source() -> None:
    step = _transform("type_coerce", _converted("amount", "int"))
    state, blob = _source_and_blob(b"amount\n5\n", step, _gate("row['amount'] * 2 > 3", reads="after"))
    assert [d["severity"] for d in _request(state, blob) if d["severity"] != "info"] == []


_NUMERIC = "aggregation_numeric_value_field_type_mismatch_against_source_schema"
_DECLARED = "declared_input_type_mismatch_against_source_schema"


def _consumer(code: str, reads: str, field: str = "amount") -> NodeSpec:
    if code == _NUMERIC:
        return _node(
            "stats",
            "aggregation",
            reads,
            plugin="batch_stats",
            on_success="out",
            on_error="discard",
            options={"schema": {"mode": "observed"}, "value_field": field, "compute_mean": True},
        )
    return replace(
        _transform("passthrough", {"schema": {"mode": "flexible", "fields": [f"{field}: int"]}}, reads=reads, on_success="out"), id="copy"
    )


@pytest.mark.parametrize("code", [_NUMERIC, _DECLARED])
@pytest.mark.parametrize("other_csv", [True, False])
def test_queue_inputs_warn_only_for_unchanged_csv_values(code: str, other_csv: bool) -> None:
    queue = _node("inbound", "queue", "inbound")
    state, blob = _source_and_blob(b"amount\n5\n", queue, _consumer(code, "inbound"), on_success="inbound")
    other = (
        state.sources["main"]
        if other_csv
        else SourceSpec(
            plugin="json",
            on_success="inbound",
            options={"path": "numbers.json", "schema": {"mode": "fixed", "fields": ["amount: int"]}},
            on_validation_failure="discard",
        )
    )
    diagnostics = _request(state.with_named_source("other", other), blob)
    assert not any(d["severity"] == "blocking" for d in diagnostics)
    warnings = [d for d in diagnostics if d["code"] == code]
    assert [(d["evidence_locator"]["source_name"], d["severity"]) for d in warnings] == (
        [("main", "warning"), ("other", "warning")] if other_csv else [("main", "warning")]
    )
    for warning in warnings:
        assert "arrive unchanged fail" in warning["message"] and "does not stop the run" in warning["message"]


def test_warnings_about_many_declared_fields_never_refuse_the_pipeline() -> None:
    names = [f"n{number}" for number in range(generation._MAX_LISTED_TYPE_FINDINGS + 1)]
    content = (",".join(names) + "\n" + ",".join("5" for _ in names) + "\n").encode()
    schema = {"mode": "flexible", "fields": [f"{name}: int" for name in names]}
    copy = replace(_transform("passthrough", {"schema": schema}, reads="inbound", on_success="out"), id="copy")
    numbers = SourceSpec(
        plugin="json",
        on_success="inbound",
        options={"path": "numbers.json", "schema": {"mode": "observed"}},
        on_validation_failure="discard",
    )
    state, blob = _source_and_blob(
        content, _node("inbound", "queue", "inbound"), copy, on_success="inbound", other_sources={"other": numbers}
    )
    findings = [d for d in _request(state, blob) if d["code"] != "source_inspection_warning"]
    assert [d["severity"] for d in findings] == ["warning"] * generation._MAX_LISTED_TYPE_FINDINGS
    assert findings[-1]["message"].endswith(" Further findings of this kind, not listed: 1.")


@pytest.mark.parametrize("through", ["nothing", "queue", "queue and passthrough"])
def test_an_output_of_two_sources_is_not_refused_for_one_of_them(through: str) -> None:
    reads = "out" if through == "nothing" else "inbound"
    nodes = {
        "nothing": [],
        "queue": [_node("inbound", "queue", "inbound"), _gate("True", reads=reads)],
        "queue and passthrough": [
            _node("inbound", "queue", "inbound"),
            _transform("passthrough", {"schema": {"mode": "observed"}}, reads=reads, on_success="out"),
        ],
    }[through]
    numbers = SourceSpec(
        plugin="json", on_success=reads, options={"path": "n.json", "schema": {"mode": "observed"}}, on_validation_failure="discard"
    )
    state, blob = _source_and_blob(b"id\n5\n", *nodes, on_success=reads, other_sources={"other": numbers})
    options = {"path": "outputs/o.json", "schema": {"mode": "flexible", "fields": ["id: int"]}}
    state = replace(state, outputs=(replace(state.outputs[0], options=options),))
    assert [(d["code"], d["severity"]) for d in _request(state, blob) if d["severity"] != "info"] == [(_DECLARED, "warning")]


@pytest.mark.parametrize("header, mapping", [("id", {}), ("order_id", {"field_mapping": {"order_id": "id"}})])
def test_an_output_that_wants_a_number_is_refused_by_the_name_that_the_rows_carry(header: str, mapping: dict[str, Any]) -> None:
    state, blob = _source_and_blob(f"{header}\n5\n".encode(), on_success="out", options=mapping)
    options = {"path": "outputs/o.json", "schema": {"mode": "flexible", "fields": ["id: int"]}}
    state = replace(state, outputs=(replace(state.outputs[0], options=options),))
    assert [(d["code"], d["severity"]) for d in _request(state, blob) if d["severity"] != "info"] == [(_DECLARED, "blocking")]


@pytest.mark.parametrize("code", [_NUMERIC, _DECLARED])
def test_consumers_use_the_mapped_name_and_original_header_for_evidence(code: str) -> None:
    content = b"Amount Due\n5\n"
    mapping = {"field_mapping": {"amount_due": "amount"}}
    (found,) = [d for d in _request(*_source_and_blob(content, _consumer(code, "rows"), options=mapping)) if d["code"] == code]
    assert found["severity"] == "blocking"
    assert found["evidence_locator"]["field"] == "amount" and found["evidence_locator"]["inferred_sample_type"] == "int"
    converted = _transform("type_coerce", _converted("amount", "int"))
    after = _request(*_source_and_blob(content, converted, _consumer(code, "after"), options=mapping))
    assert all(d["code"] != code for d in after)
    empty = _request(*_source_and_blob(b"amount\n", _consumer(code, "rows")))
    assert all(d["code"] != code for d in empty)


def test_numeric_consumer_reads_the_exact_configured_name() -> None:
    step = _transform("value_transform", {"schema": {"mode": "observed"}, "operations": [{"target": "amount ", "expression": "1"}]})
    diagnostics = _request(*_source_and_blob(b"amount\n5\n", step, _consumer(_NUMERIC, "after", "amount ")))
    assert not any(d["code"] == _NUMERIC or d["severity"] == "blocking" for d in diagnostics)


@pytest.mark.parametrize("code", [_NUMERIC, _DECLARED])
def test_mapped_away_header_does_not_type_a_field_from_an_expanded_document(code: str) -> None:
    options = {"field_mapping": {"amount": "text"}}
    content = b'amount,document\n5,"[{""amount"":7}]"\n'
    step = _transform(
        "blob_json_expand",
        {
            "schema": {"mode": "observed"},
            "source": "field",
            "text_field": "document",
            "format": "json",
            "fields": ["amount"],
            "include_record_index": False,
        },
    )
    consumer = _consumer(code, "after")
    diagnostics = _request(*_source_and_blob(content, step, consumer, options=options))
    direct = _request(*_source_and_blob(content, _consumer(code, "rows"), options=options))
    assert all(d["code"] != code for d in direct)
    assert not any(d["code"] == code or d["severity"] == "blocking" for d in diagnostics)


@pytest.mark.parametrize("output", [True, False])
@pytest.mark.parametrize(
    "plugin,extras,content",
    [
        ("blob_csv_expand", {"include_row_index": False}, b'amount\n"id\n1"\n'),
        ("blob_json_expand", {"include_record_index": False, "format": "json", "fields": ["id"]}, b'amount\n"[{""id"":1}]"\n'),
    ],
)
def test_removed_field_does_not_conflict_with_an_optional_declaration(
    output: bool, plugin: str, extras: dict[str, Any], content: bytes
) -> None:
    step = _transform(
        plugin,
        {"schema": {"mode": "observed"}, "source": "field", "text_field": "amount", **extras},
        on_success="out" if output else "after",
    )
    state, blob = _source_and_blob(content, step)
    options = {"schema": {"mode": "flexible", "fields": ["amount: int?"]}}
    if output:
        state = replace(state, outputs=(replace(state.outputs[0], options={"path": "outputs/o.json", **options}),))
    else:
        state = state.with_node(replace(_transform("passthrough", options, reads="after", on_success="out"), id="copy"))
    assert not any(d["code"] == _DECLARED or d["severity"] == "blocking" for d in _request(state, blob))


@pytest.mark.parametrize("condition", ["'none'", "row['id'] > 1", "row['missing'] == 'x'"])
def test_a_gate_failure_blocks_only_when_no_row_can_get_past_it(condition: str) -> None:
    gate = _gate(condition, reads="checked")
    for first, severity in [("True", "warning"), ("row['id'] == '1'", "warning"), ("False", "blocking")]:
        split = _gate(first, node_id="split", on_false="checked")
        assert _found(_ONE_BAD_ROW, split, gate) == [("the_gate", severity)]


def test_one_failing_row_is_a_warning() -> None:
    assert _found(_ONE_BAD_ROW, _gate(_FIRST_LETTER, on_error="out")) == [("the_gate", "warning")]
    assert _found(_ONE_BAD_ROW, _gate(_FIRST_LETTER, on_error="discard")) == [("the_gate", "warning")]


def test_a_condition_that_holds_for_every_row_gives_no_finding() -> None:
    assert _found(_ONE_BAD_ROW, _gate("row['status'] == 'ok'")) == []


@pytest.mark.parametrize(
    ("condition", "severity", "index"),
    [
        ("row.get('typo')", "blocking", 0),
        ("row['status'] if False else None", "blocking", 0),
        ("'other'", "blocking", 0),
        ("'other' if True else 'true'", "blocking", 0),
        ("row['status'] + '!'", "blocking", 0),
        ("'!' + row['status']", "blocking", 0),
        ("row['status'] + 'e'", "warning", 0),
        ("len(row['status'])", "warning", 0),
        ("row['status']", "warning", 1),
    ],
)
def test_gate_result_must_name_a_configured_route(condition: str, severity: str, index: int) -> None:
    content = b"id,status\n1,true\n2,unlisted_value\n"
    (found,) = _diagnostics(content, _gate(condition))
    assert (found["severity"], found["evidence_locator"]["sample_row_index"]) == (severity, index)
    assert "no configured route" in found["message"]
    assert ("on_error" in found["message"]) is (severity == "warning")
    assert "routes" in found["suggested_repair"]
    assert "unlisted_value" not in str(found)
    named = replace(_gate("row['status']"), routes={"true": "out", "unlisted_value": "out"})
    assert _found(content, named) == []


def test_a_label_outside_the_sample_could_still_match() -> None:
    content = _LONGER_THAN_THE_SAMPLE + b"2,true\n"
    (found,) = _diagnostics(content, _gate("row['status']"))
    assert found["severity"] == "warning"
    assert "every sampled row" in found["message"]
    assert "does not stop the run" in found["message"]


@pytest.mark.parametrize("content", [b"id,status\n1,ok\n2,ok\n", _LONGER_THAN_THE_SAMPLE])
def test_division_by_zero_on_every_sampled_row_is_a_warning(content: bytes) -> None:
    assert _found(content, _gate("1 / (len(row['status']) - 2) > 0")) == [("the_gate", "warning")]


@pytest.mark.parametrize(
    ("condition", "severity"),
    [
        ("row['id'] > 1", "blocking"),
        ("not (row['id'] > 5)", "blocking"),
        ("row['missing'] == 'ok'", "blocking"),
        ("row.get('missing') >= 5", "blocking"),
        ("row.get('missing') > 'x'", "warning"),
        ("len(row['missing']) > 0", "blocking"),
        ("'x' in [row['id'], row['missing']]", "blocking"),
        ("row['missing'] or row['id']", "blocking"),
        ("row['missing'] and row['id']", "blocking"),
        ("row['id'] == '1' and row['missing']", "warning"),
        ("-5 <= row.get('missing')", "blocking"),
        ("True if row['id'] > 0 else False", "blocking"),
        ("True if row['missing'] else False", "blocking"),
        ("row['missing'] if row['id'] == '1' else False", "warning"),
        ("False if row['id'] != '1' else row['missing']", "warning"),
        ("'0' < row['missing'] < '9'", "blocking"),
        ("'0' < row['id'] < row['missing']", "warning"),
        ("row['id'] != '1' or row['missing']", "warning"),
        ("len(row['id']) > '3'", "warning"),
        ("1 >= row['id']", "blocking"),
        ("row['id'] < -1", "blocking"),
        ("row.get('id') <= 1.5", "blocking"),
        ("0 < row['id'] < 9", "blocking"),
        ("row['id'] > 1 and row['status'] == 'ok'", "blocking"),
        ("(row['id'] > 1 or row['status'] == 'ok') and row['status'] != ''", "blocking"),
        ("row['id'] + 1 > 3", "blocking"),
        ("1.5 + row['id'] > 3", "blocking"),
        ("row['id'] - 1 == 0", "blocking"),
        ("row['id'] / 2 == 1", "blocking"),
        ("7 // row.get('id') == 1", "blocking"),
        ("-row['id'] < 0", "blocking"),
        ("+row['id'] == 1", "blocking"),
        ("row['id'] == '1' and row['id'] + 1 > 3", "warning"),
        ("row['id'] + row['status'] > 3", "warning"),
        ("row['id'] in 5", "warning"),
        ("not row['id'] or row['status'][5] == 'x'", "warning"),
        ("row['status'] == 'ok' and row['id'] > 1", "warning"),
        ("'0' < row['id'] < 9", "warning"),
        ("row['status'][5] > 1", "warning"),
        ("row['id'] > row['status'][5]", "warning"),
        ("row['id'] == 1 or row['status'][5] == 'x'", "warning"),
        ("len(row['status']) / 0 > 1", "warning"),
    ],
)
def test_only_unavoidable_field_and_ordering_errors_block(condition: str, severity: str) -> None:
    assert _found(_LONGER_THAN_THE_SAMPLE, _gate(condition, on_error="discard")) == [("the_gate", severity)]


def test_beyond_the_sample_a_later_operand_may_never_be_evaluated() -> None:
    """Every sampled row goes on to the second operand and fails there; the row after them does not."""
    content = b"id,status\n" + b"1,ok\n" * 100 + b"2,ok\n"
    condition = "row['id'] == '2' or row['status'] > 1"
    assert _found(content, _gate(condition, on_error="discard")) == [("the_gate", "warning")]


@pytest.mark.parametrize("destination", ["discard", "out"])
@pytest.mark.parametrize("content", [_LONGER_THAN_THE_SAMPLE, b"id,status\n3\n" + b"1,ok\n" * 101])
def test_a_rejection_output_can_receive_rows_beyond_the_sample(content: bytes, destination: str) -> None:
    severity = "blocking" if destination == "discard" else "warning"
    assert _found(content, _gate("row['id'] > 1"), on_validation_failure=destination) == [("the_gate", severity)]
    assert _found(b"id\n1\n", _gate("row['id'] > 1"), on_validation_failure=destination) == [("the_gate", "blocking")]


@pytest.mark.parametrize("content", [b"id\n1\n", _LONGER_THAN_THE_SAMPLE])
def test_another_source_has_its_own_way_to_the_output(content: bytes) -> None:
    other = {"second": SourceSpec(plugin="null", on_success="out", options={}, on_validation_failure="discard")}
    assert _found(content, _gate("row['id'] > 1"), other_sources=other) == [("the_gate", "warning")]
    assert _found(content, _gate("row['id'] > 1")) == [("the_gate", "blocking")]


@pytest.mark.parametrize("guaranteed", [[], ["id"]])
def test_passthrough_preserves_text_with_or_without_guarantees(guaranteed: list[str]) -> None:
    copy = _transform("passthrough", {"schema": {"mode": "observed", "guaranteed_fields": guaranteed}})
    assert _found(_LONGER_THAN_THE_SAMPLE, copy, _gate("row['id'] > 1", reads="after")) == [("the_gate", "blocking")]


@pytest.mark.parametrize("condition", ["row['id'] > 1", "row['missing'] == 'x'"])
def test_a_fork_can_deliver_elsewhere_beyond_the_byte_cut(condition: str) -> None:
    content = b"id,status\n1,ok\n2," + b"x" * 8192 + b"\n"
    fork = _gate("row['id'] != ''", node_id="split", on_true="fork", fork_to=("out", "checked"))
    assert _found(content, fork, _gate(condition, reads="checked")) == [("the_gate", "warning")]
    assert _found(content, _gate(condition)) == [("the_gate", "blocking")]


def test_each_gate_is_judged_independently() -> None:
    earlier = _gate(_FIRST_LETTER, node_id="earlier", on_true="checked", on_false="checked")
    later = _gate("row['id'] > 1", reads="checked")
    assert _found(b"id,status\n1,ok\n2,\n", earlier, later) == [("earlier", "warning"), ("the_gate", "blocking")]
    assert _found(b"id,status\n1,ok\n2,\n", earlier) == [("earlier", "warning")]


@pytest.mark.parametrize("kind", ["coalesce", "row_union"])
def test_a_join_delivers_text_only_when_every_branch_does(kind: str) -> None:
    fork = _gate("True", node_id="fork", on_true="fork", fork_to=("left", "right"))

    def join(right: str) -> NodeSpec:
        return _node("joined", kind, "left", branches={"left": "left", "right": right}, merge="union", on_success="joined")

    gate = _gate("row['id'] > 1", reads="joined")
    assert _found(_ONE_BAD_ROW, fork, join("right"), gate) == [("the_gate", "blocking")]
    number = _transform("type_coerce", _converted("id", "int"), reads="right")
    assert _found(_ONE_BAD_ROW, fork, number, join("after"), gate) == []
    assert _found(_ONE_BAD_ROW, fork, join("right"), _gate("row['missing'] == 'x'", reads="joined")) == [("the_gate", "warning")]


def test_a_draft_whose_steps_go_round_in_a_circle_is_checked_to_its_end() -> None:
    queue = _node("round", "queue", "round")
    onward = _gate("row['id'] != ''", node_id="onward", reads="round", on_true="back", on_false="kept")
    back = _transform("passthrough", {"schema": {"mode": "observed"}}, reads="back", on_success="round")
    assert _found(b"id\n1\n", queue, onward, back, _gate("row['id'] > 1", reads="kept"), on_success="round") == [("the_gate", "warning")]


@pytest.mark.parametrize("sent_on", ["row['id'] == ''", "row['id'] != ''"])
def test_a_long_line_of_steps_is_followed_to_its_end(sent_on: str) -> None:
    length = 340
    steps = [
        replace(_transform("passthrough", {"schema": {"mode": "observed"}}, reads=f"s{step}", on_success=f"s{step + 1}"), id=f"step_{step}")
        for step in range(length)
    ]
    earlier = _gate(sent_on, node_id="earlier", on_true="s0")
    severity = "blocking" if sent_on == "row['id'] != ''" else "warning"
    assert _found(b"id\n1\n2\n", earlier, *steps, _gate("row['id'] > 1", reads=f"s{length}")) == [("the_gate", severity)]


def test_the_locator_names_the_first_failing_sample_even_when_routed_elsewhere() -> None:
    content = b"id,status\n1,\n2,\n3,late\n"
    earlier = _gate("row['id'] != '1'", node_id="earlier", on_true="checked")
    (found,) = _diagnostics(content, earlier, _gate(_FIRST_LETTER, reads="checked"))
    assert (found["severity"], found["evidence_locator"]["sample_row_index"]) == ("warning", 0)


@pytest.mark.parametrize(
    ("content", "condition", "severity", "row"),
    [(b"id,status\n1,ok\n2,\n", _FIRST_LETTER, "warning", 1), (b"id,status\n1,ok\n2,ok\n", "row['id'] > 1", "blocking", 0)],
)
def test_the_locator_counts_the_failing_row_from_the_first(content: bytes, condition: str, severity: str, row: int) -> None:
    (found,) = _diagnostics(content, _gate(condition))
    assert (found["severity"], found["evidence_locator"]["sample_row_index"]) == (severity, row)


def test_a_gate_before_that_could_grow_a_string_is_never_evaluated() -> None:
    earlier = _gate("row['id'] * 100000 != ''", node_id="earlier", on_true="checked")
    evaluated: list[str] = []
    original = ExpressionParser.evaluate

    def evaluate(self: Any, context: Any) -> Any:
        evaluated.append(repr(self))
        return original(self, context)

    with patch.object(ExpressionParser, "evaluate", evaluate):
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
    "step",
    [
        _transform("passthrough", {"schema": {"mode": "observed"}}),
        _transform("passthrough", {"schema": {"mode": "fixed", "fields": ["id: str"]}}),
        _transform("value_transform", {"schema": {"mode": "observed"}, "operations": [{"target": "size", "expression": "len(row['id'])"}]}),
    ],
)
def test_a_step_that_preserves_absence_still_allows_value_dependent_errors(step: NodeSpec) -> None:
    assert _found(_ONE_BAD_ROW, step, _gate(_FIRST_LETTER, reads="after")) == [("the_gate", "warning")]
    assert _found(_ONE_BAD_ROW, step, _gate("row['missing'] == 'x'", reads="after")) == [("the_gate", "blocking")]


@pytest.mark.parametrize("guaranteed", [(), ("status",)])
def test_rewriting_another_operand_keeps_a_proven_type_failure_as_a_warning(guaranteed: tuple[str, ...]) -> None:
    def verdict(field: str, to: str) -> list[tuple[str, str]]:
        step = _transform("type_coerce", _converted(field, to, guaranteed=guaranteed))
        return _found(_ONE_BAD_ROW, step, _gate("row['id'] > 1 or row['status'][0] == 'o'", reads="after"))

    assert verdict("id", "int") == []
    assert verdict("status", "str") == [("the_gate", "warning")]
    assert verdict("status2", "str") == [("the_gate", "blocking")]


@pytest.mark.parametrize("test", ["True", "False"])
def test_a_constant_conditional_checks_only_the_selected_arm(test: str) -> None:
    step = _transform(
        "value_transform", {"schema": {"mode": "observed"}, "operations": [{"target": "size", "expression": "len(row['id'])"}]}
    )
    bad, other = "row['amount'] > 10", "row['size'] > 0"
    left, right = (bad, other) if test == "True" else (other, bad)
    content = b"id,amount\na,foo\nb,bar\n"
    selected = _gate(f"{left} if {test} else {right}", reads="after")
    (finding,) = [item for item in _request(*_source_and_blob(content, step, selected)) if item["code"] == _MISMATCH]
    diagnostic = ProofDiagnostic.model_validate(finding)
    assert diagnostic.severity == "warning"
    assert diagnostic.evidence_locator.field == "amount"
    assert diagnostic.evidence_locator.sample_row_index is None
    assert _found(content, step, _gate(f"{right} if {test} else {left}", reads="after")) == []


def test_a_step_that_cannot_be_built_proves_nothing() -> None:
    step = _transform("type_coerce", {"schema": {"mode": "observed"}, "conversions": [{"field": "status", "to": "nothing"}]})
    assert _found(_ONE_BAD_ROW, step, _gate("row['id'] > 1", reads="after")) == []


def test_a_transform_can_write_the_header_instead_of_the_runtime_name() -> None:
    step = _transform("value_transform", {"schema": {"mode": "observed"}, "operations": [{"target": "Order Status", "expression": "1"}]})
    assert _found(b"id,Order Status\n1,ok\n", step, _gate("row['Order Status'] > 1", reads="after")) == [("the_gate", "warning")]


def test_a_declared_conversion_of_another_field_cannot_prove_absence() -> None:
    step = _transform(
        "type_coerce",
        {
            "schema": {"mode": "flexible", "fields": ["status: str"]},
            "conversions": [{"field": "status", "to": "str"}],
        },
    )
    assert _found(_ONE_BAD_ROW, step, _gate("row['missing'] == 'x'", reads="after")) == [("the_gate", "warning")]
    assert _found(_ONE_BAD_ROW, step, _gate("row['id'] > 1", reads="after")) == [("the_gate", "blocking")]


@pytest.mark.parametrize("spelling", ["order_status", "Order Status"])
def test_a_field_that_a_step_sets_anew_is_not_judged_by_its_value_in_the_file(spelling: str) -> None:
    step = _transform(
        "value_transform", {"schema": {"mode": "observed"}, "operations": [{"target": "order_status", "expression": "len(row['id'])"}]}
    )
    assert _found(b"id,Order Status\n1,ok\n", step, _gate(f"row['{spelling}'] > 1", reads="after")) == []


@pytest.mark.parametrize("condition", ["row['id'] > 1", "row['missing'] == 'x'"])
def test_every_queue_input_must_preserve_the_field(condition: str) -> None:
    other = {"second": SourceSpec(plugin="null", on_success="inbound", options={}, on_validation_failure="discard")}
    queue = _node("inbound", "queue", "inbound")
    gate = _gate(condition, reads="inbound")
    assert _found(_ONE_BAD_ROW, queue, gate, on_success="inbound") == [("the_gate", "blocking")]
    assert _found(_ONE_BAD_ROW, queue, gate, on_success="inbound", other_sources=other) == [("the_gate", "warning")]
    split = _gate("row['status'] == 'ok'", node_id="split", on_true="inbound", on_false="change")
    step = _transform(
        "value_transform",
        {
            "schema": {"mode": "observed"},
            "operations": [
                {"target": "id", "expression": "1"},
                {"target": "missing", "expression": "'x'"},
            ],
        },
        reads="change",
        on_success="inbound",
    )
    assert _found(_ONE_BAD_ROW, split, step, queue, gate) == [("the_gate", "warning")]


@pytest.mark.parametrize("written", ["order_total", "Order Total"])
@pytest.mark.parametrize("read", ["order_total", "Order Total"])
def test_one_way_that_sets_the_field_under_either_name_leaves_a_warning(read: str, written: str) -> None:
    split = _gate("row['id'] == '1'", node_id="split", on_true="inbound", on_false="change")
    step = _transform(
        "value_transform",
        {"schema": {"mode": "observed"}, "operations": [{"target": written, "expression": "5"}]},
        reads="change",
        on_success="inbound",
    )
    queue = _node("inbound", "queue", "inbound")
    found = _found(b"id,Order Total\n1,5\n2,5\n", split, step, queue, _gate(f"row['{read}'] > 1", reads="inbound"))
    assert found == [("the_gate", "blocking" if (read, written) == ("order_total", "Order Total") else "warning")]


def test_each_gate_is_evaluated_once_per_sampled_row() -> None:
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
    original = ExpressionParser.evaluate

    def evaluate(self: Any, context: Any) -> Any:
        nonlocal evaluations
        evaluations += 1
        return original(self, context)

    rows = 50
    with patch.object(ExpressionParser, "evaluate", evaluate):
        found = _found(b"id,status\n" + b"1,ok\n" * rows, *chain, _gate("row['id'] != ''", node_id="last", reads=f"c{length}"))
    assert found == [(f"number_{step}", "warning") for step in range(length)]
    assert evaluations == rows * (len(chain) + 1)


def test_an_evaluation_that_ran_out_of_memory_here_is_not_certain_to_do_so_in_the_run() -> None:
    def out_of_memory(self: Any, node: Any) -> Any:
        raise MemoryError("simulated allocation failure")

    with patch.object(_ExpressionEvaluator, "visit", out_of_memory):
        (found,) = _diagnostics(_ONE_BAD_ROW, _gate(_FIRST_LETTER))
    assert found["severity"] == "warning"
    assert "simulated" not in found["message"]


def test_a_text_source_over_a_csv_file_is_not_read_as_csv() -> None:
    assert _found(b"id,status\n1,ok\n", _gate("row['line'] != ''"), plugin="text", options={"column": "line"}) == []
    assert _found(b"id,status\n1,ok\n", _gate("row['id'] > 1"), plugin="text") == []


def test_a_source_that_cannot_read_the_file_gives_no_finding() -> None:
    mapping = {"field_mapping": {"absent": "x"}}
    assert _found(_ONE_BAD_ROW, _gate(_FIRST_LETTER), options=mapping, also_blocks=("csv_source_field_resolution_error",)) == []


def test_the_text_explains_why_no_row_gets_through_without_offering_on_error() -> None:
    for condition in ("row['id'] > 1", "row['missing'] == '1'"):
        (refused,) = _diagnostics(_ONE_BAD_ROW, _gate(condition))
        assert "cannot be evaluated for any row of the source" in refused["message"]
        assert "no row gets through the gate" in refused["message"]
        assert "on_error" not in refused["suggested_repair"]


@pytest.mark.parametrize(
    ("condition", "field", "repair"),
    [
        ("row['id'][3] == row['missing']", "missing", "Compare 'missing' with the source's field names"),
        ("(10 / len(row['status']) > 1) == (row['id'] > 1)", "id", "including id: int"),
        ("row['missing'] == 'x' or row['id'] > 1", "missing", "Compare 'missing' with the source's field names"),
        ("row['missing'] > 1", "missing", "Compare 'missing' with the source's field names"),
    ],
)
def test_a_refusal_names_the_field_that_justifies_it(condition: str, field: str, repair: str) -> None:
    """The first error of the sample may be another one, which only some rows have."""
    (refused,) = _diagnostics(b"id,status\n1,\n2,ok\n", _gate(condition))
    assert refused["severity"] == "blocking"
    assert refused["evidence_locator"]["field"] == field
    assert repair in refused["suggested_repair"]
    assert "indexes past the end" not in refused["message"] and "divides by zero" not in refused["message"]


def test_a_name_that_is_not_in_the_file_is_not_called_a_missing_type() -> None:
    (looked_up,) = _diagnostics(b"id\n1\n", _gate("row['amuont'] > 1"))
    (got,) = _diagnostics(b"id\n1\n", _gate("row.get('amuont') > 1"))
    assert "numeric" not in looked_up["suggested_repair"]
    assert "looks up a key that is not there" in looked_up["message"]
    assert "row.get() of an absent field yields None" in got["message"]


def test_a_warning_explains_where_the_failing_row_goes() -> None:
    (noted,) = _diagnostics(_ONE_BAD_ROW, _gate(_FIRST_LETTER))
    assert "leaves through on_error" in noted["message"]
    assert "does not stop the run" in noted["message"]
    assert "fails on every sampled row" not in noted["message"]
    assert "on_error" not in noted["suggested_repair"]


def test_the_text_says_when_no_sampled_row_passed() -> None:
    (found,) = _diagnostics(_LONGER_THAN_THE_SAMPLE, _gate("1 / (len(row['status']) - 2) > 0", on_error="discard"))
    assert found["severity"] == "warning"
    assert "fails on every sampled row" in found["message"]


def test_the_type_to_declare_is_offered_for_the_name_in_the_run() -> None:
    (found,) = _diagnostics(
        b"id,Order Amount\n1,12\n", _gate("row['Order Amount'] > 1"), options={"field_mapping": {"order_amount": "amount"}}
    )
    assert "including amount: int" in found["suggested_repair"]


def test_the_suggested_underscore_declaration_passes_the_source_check() -> None:
    options = {"field_mapping": {"order_amount": "_amount"}}
    content = b"id,Order Amount\n1,12\n"
    gate = _gate("row['_amount'] > 1")
    (found,) = _diagnostics(content, gate, options=options)
    assert "including _amount: int" in found["suggested_repair"]
    declared = options | {"schema": {"mode": "fixed", "fields": ["id: int", "_amount: int"]}}
    assert _found(content, gate, options=declared) == []
    state, blob = _source_and_blob(content, gate, options=declared)
    sample = sample_csv_source(state.sources["main"], content=blob.verified_prefix, total_size_bytes=blob.total_size_bytes)
    assert sample.is_every_row
    (row,) = sample.rows
    assert row.to_dict() == {"id": 1, "_amount": 12}
    assert type(row["_amount"]) is int
    assert gate.condition is not None
    assert ExpressionParser(gate.condition).evaluate(row) is True
    output = replace(state.outputs[0], options={"path": "outputs/o.json", "schema": declared["schema"]})
    verdict = replace(state, outputs=(output,)).validate()
    assert verdict.is_valid, verdict.errors


def test_no_type_is_offered_for_a_name_the_source_mapping_removed() -> None:
    options = {"field_mapping": {"order_amount": "_amount"}}
    (found,) = _diagnostics(b"id,Order Amount\n1,12\n", _gate("row['order_amount'] > 1"), options=options)
    assert "order_amount: int" not in found["suggested_repair"] and "field_mapping" in found["suggested_repair"]


@pytest.mark.parametrize("condition", [_FIRST_LETTER, "row['id'] > 1", "row['statsu'] == 'ok'", "row.get('statsu') > 'a'"])
@pytest.mark.parametrize("on_error", ["out", "discard"])
def test_no_text_quotes_a_row_or_calls_the_check_wrong(condition: str, on_error: str) -> None:
    (found,) = _diagnostics(b"id,status\n731942,sentinel\n4,\n", _gate(condition, on_error=on_error))
    text = f"{found['message']} {found['suggested_repair']}"
    assert "731942" not in text and "sentinel" not in text
    assert "tell the user" not in text.lower() and "cannot judge" not in text and "raw header" not in text
    assert len(found["message"]) <= 1000 and len(found["suggested_repair"]) <= 1000
