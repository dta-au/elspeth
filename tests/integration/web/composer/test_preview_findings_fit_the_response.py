"""Every finding of the source proof can be handed out by ``preview_pipeline``.

The response contract admits no empty evidence besides the field and the
plugin, so a finding without a failed sample row has to leave the row out.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest

from elspeth.composer_mcp.server import _dispatch_tool
from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.contracts.tier_registry import FrameworkBugError
from elspeth.core.expression_parser import ExpressionParser
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.discovery_response import admit_discovery_result
from elspeth.web.composer.state import CompositionState, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools import generation
from elspeth.web.composer.tools._common import _serialize_set_pipeline_arguments
from elspeth.web.composer.tools._generation_responses import PreviewResponse
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.dependencies import create_catalog_service
from tests.helpers.session_fences import fenced_operation_context
from tests.helpers.source_proof import checked_source_proof
from tests.helpers.tool_calls import execute_tool
from tests.integration.web.composer.test_csv_blob_header_mismatch import (
    _catalog,
    _insert_blob,
    _passing_runtime_preflight,
    _session_engine,
)
from tests.integration.web.composer.test_freeform_proposal_prevalidation import (
    _harness,
    _raw_tool_turn,
    _ScriptedProvider,
)
from tests.unit.web.composer.conftest import _fake_llm_response
from tests.unit.web.composer.test_service import _assert_checkpoint_reply
from tests.unit.web.composer.tools.test_gate_check_verdict import _converted, _gate, _node, _source_and_blob, _transform

_GATE = "gate_expression_type_mismatch_against_source_schema"
_NUMERIC = "aggregation_numeric_value_field_type_mismatch_against_source_schema"
_DECLARED = "declared_input_type_mismatch_against_source_schema"
_INSPECTION = "source_inspection_failed"
_RESOLUTION = "csv_source_field_resolution_error"

_TO_TEXT = _transform("type_coerce", _converted("x", "str"))
_TWO_ROWS = b"x,y\n1,a\n2,b\n"

type _Findings = tuple[Mapping[str, Any], ...]


def test_a_warning_without_a_failed_row_reaches_the_model(tmp_path: Path) -> None:
    content = b"x\na\n"
    engine, session_id = _session_engine()
    blob_id = _insert_blob(engine, session_id, tmp_path, filename="a.csv", mime_type="text/csv", content=content)
    state, _blob = _source_and_blob(content, _TO_TEXT, _gate("row['x'] > 0", reads="after"), options={"blob_ref": blob_id})
    catalog = _catalog()
    with fenced_operation_context(engine, session_id) as operation:
        result = execute_tool(
            "preview_pipeline",
            {},
            state,
            catalog,
            plugin_snapshot=catalog.snapshot,
            session_engine=engine,
            session_id=session_id,
            session_operation_context=operation,
            session_operation_authority=SQLiteLocalSessionOperationAuthority(engine),
            data_dir=str(tmp_path),
            runtime_preflight=_passing_runtime_preflight,
        )
    answer = json.loads(json.dumps(admit_discovery_result("preview_pipeline", result).to_dict()))
    (found,) = [d for d in answer["data"]["proof_diagnostics"] if d["code"] == _GATE]
    assert found["severity"] == "warning" and found["evidence_locator"]["field"] == "x"
    assert "sample_row_index" not in found["evidence_locator"]


def test_a_preview_of_the_standalone_server_fits_the_same_answer(tmp_path: Path) -> None:
    """That server has no stored files, so its proof reports the source as unavailable."""
    state, _blob = _source_and_blob(b"x\na\n", _TO_TEXT, _gate("row['x'] > 0", reads="after"))
    preview = _dispatch_tool("preview_pipeline", {}, state, create_catalog_service(), tmp_path)
    assert preview["success"] is True
    answer = PreviewResponse.model_validate(json.loads(json.dumps(preview["data"])))
    assert [(found.code, found.severity) for found in answer.proof_diagnostics] == [("source_blob_unavailable", "blocking")]


@pytest.mark.asyncio
async def test_gate_warning_allows_the_turn_to_propose_the_renamed_pipeline(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    session_id = UUID(harness.session_id)
    with fenced_operation_context(harness.engine, session_id, operation_kind=SessionOperationKind.CREATE) as operation:
        blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
            session_id, "a.csv", b"x\na\n", "text/csv", session_operation_context=operation, origin=UserRequest()
        )
    state = CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={"path": blob.storage_path, "blob_ref": str(blob.id), "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=(_TO_TEXT, _gate("row['x'] > 0", reads="after")),
        edges=(),
        outputs=(
            OutputSpec(
                name="out",
                plugin="json",
                options={
                    "path": str(tmp_path / "outputs" / harness.session_id / "result.jsonl"),
                    "schema": {"mode": "observed"},
                    "format": "jsonl",
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )
    # Submit the whole graph for prevalidation, changing only its name.
    arguments, error = _serialize_set_pipeline_arguments(state)
    assert arguments is not None, error
    arguments["metadata"]["name"] = "Reviewed orders"
    reply = "The renamed pipeline is ready for review."
    model = _ScriptedProvider(
        _raw_tool_turn("preview", "preview_pipeline", {}),
        _raw_tool_turn("rename", "set_pipeline", arguments),
        _fake_llm_response(content=reply),
    )
    with patch("litellm.acompletion", new=model.complete):
        result = await harness.service.compose(
            "Preview the pipeline, then propose renaming it to Reviewed orders.",
            [],
            state,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    requests = model.message_snapshots
    (preview,) = [m for m in requests[1] if m["role"] == "tool" and m["tool_call_id"] == "preview"]
    answer = json.loads(preview["content"])
    assert answer["success"] is True
    assert answer["validation"]["errors"] == answer["runtime_preflight"]["errors"] == answer["data"]["preview_errors"] == []
    assert answer["data"]["preview_is_valid"] is True
    (finding,) = answer["data"]["proof_diagnostics"]
    assert (finding["code"], finding["severity"]) == (_GATE, "warning")
    evidence = finding["evidence_locator"]
    assert (evidence["blob_id"], evidence["field"]) == (str(blob.id), "x")
    assert "sample_row_index" not in evidence

    assert [call.tool_name for call in result.tool_invocations] == ["preview_pipeline", "set_pipeline"]
    assert len(requests) == 3
    (renamed,) = [m for m in requests[2] if m["role"] == "tool" and m["tool_call_id"] == "rename"]
    feedback = json.loads(renamed["content"])
    assert feedback["success"] is True
    _assert_checkpoint_reply(result, reply, count=0)

    (proposal,) = await harness.sessions.list_composition_proposals(session_id)
    assert feedback["data"]["status"] == "APPROVAL_REQUIRED"
    assert feedback["data"]["proposal_id"] == str(proposal.id)
    assert (proposal.tool_call_id, proposal.tool_name, proposal.status) == ("rename", "set_pipeline", "pending")
    proposed = deep_thaw(proposal.arguments_json)
    assert proposed == arguments
    assert proposed["source"]["blob_id"] == str(blob.id)
    step, gate = proposed["nodes"]
    assert step["plugin"] == "type_coerce" and step["options"]["conversions"] == [{"field": "x", "to": "str"}]
    assert gate["input"] == step["on_success"] and gate["condition"] == "row['x'] > 0"
    assert proposed["metadata"]["name"] == "Reviewed orders"
    assert result.state is state


@dataclass(frozen=True)
class _Case:
    name: str
    finds: tuple[tuple[str, str], ...]
    produce: Callable[[], _Findings]


def _proof(state: CompositionState, blob: generation.ResolvedProofBlob | None) -> _Findings:
    result = checked_source_proof(state, context=generation._AuthoritativeProofContext(resolve=lambda _: blob))
    assert type(result) is not generation.ProofNotApplicable
    return result.diagnostics


def _csv(content: bytes, *nodes: NodeSpec, on_success: str = "rows", **options: Any) -> Callable[[], _Findings]:
    return lambda: _proof(*_source_and_blob(content, *nodes, on_success=on_success, options=options))


def _file(content: bytes, plugin: str, filename: str, mime_type: str, **options: Any) -> Callable[[], _Findings]:
    def produce() -> _Findings:
        state, blob = _source_and_blob(content, plugin=plugin, options=options)
        metadata: Any = {**blob.metadata, "filename": filename, "mime_type": mime_type}
        return _proof(state, replace(blob, metadata=metadata))

    return produce


def _unavailable(*, with_context: bool) -> _Findings:
    state, _blob = _source_and_blob(_TWO_ROWS)
    if with_context:
        return _proof(state, None)
    result = checked_source_proof(state, context=None)
    assert type(result) is generation.ProofUnavailable
    return result.diagnostics


def _too_many_sources() -> _Findings:
    others = {
        f"other_{i}": SourceSpec(plugin="csv", on_success="rows", options={"blob_ref": str(UUID(int=i))}, on_validation_failure="discard")
        for i in range(1, generation._MAX_PROOF_BLOB_SOURCES + 1)
    }
    return _proof(*_source_and_blob(_TWO_ROWS, other_sources=others))


def _out_of_memory() -> _Findings:
    with patch.object(ExpressionParser, "evaluate", autospec=True, side_effect=MemoryError):
        return _proof(*_source_and_blob(_TWO_ROWS, _gate("row['x'] == '1'")))


def _statistics(reads: str) -> NodeSpec:
    options = {"schema": {"mode": "observed"}, "value_field": "x", "compute_mean": True}
    return _node("stats", "aggregation", reads, plugin="batch_stats", on_success="out", on_error="discard", options=options)


def _typed(reads: str, *names: str, plugin: str | None = "passthrough") -> NodeSpec:
    options = {"schema": {"mode": "flexible", "fields": [f"{name}: int" for name in names]}}
    return _node("copy", "transform", reads, plugin=plugin, on_success="out", on_error="discard", options=options)


def _partly_converted(consumer: NodeSpec) -> Callable[[], _Findings]:
    """One of two ways into the queue converts the field, so only some rows arrive as text."""
    split = _gate("row['y'] == 'a'", on_true="convert", on_false="inbound")
    convert = _transform("type_coerce", _converted("x", "int"), reads="convert", on_success="inbound")
    return _csv(_TWO_ROWS, split, convert, _node("inbound", "queue", "inbound"), consumer)


def _more_types_than_listed() -> _Findings:
    names = tuple(f"c{i}" for i in range(generation._MAX_LISTED_TYPE_FINDINGS + 1))
    content = f"{','.join(names)}\n{','.join('1' * len(names))}\n".encode()
    findings = _csv(content, _typed("rows", *names))()
    expected = [(_DECLARED, "blocking")] * generation._MAX_LISTED_TYPE_FINDINGS
    assert [(item["code"], item["severity"]) for item in findings] == [*expected, ("source_inspection_warning", "info")]
    assert findings[len(expected) - 1]["message"].endswith("Further findings of this kind, not listed: 1.")
    return findings


_CASES = (
    _Case("gate, a row", ((_GATE, "blocking"),), _csv(_TWO_ROWS, _gate("row['x'] > 0"))),
    _Case("gate, a row and no field", ((_GATE, "blocking"),), _csv(_TWO_ROWS, _gate("1 / 0 == row['x']"))),
    _Case("gate, only some rows", ((_GATE, "warning"),), _csv(b'x\nok\n""\n', _gate("row['x'][0] == 'o'"))),
    _Case("gate, no row", ((_GATE, "warning"),), _csv(_TWO_ROWS, _TO_TEXT, _gate("row['x'] > 0", reads="after"))),
    _Case("gate, no row and no field", ((_GATE, "warning"),), _csv(_TWO_ROWS, _TO_TEXT, _gate("1 / 0 == row['x']", reads="after"))),
    _Case(
        "gate, repeated text",
        (("gate_expression_unbounded_string_amplification", "blocking"),),
        _csv(_TWO_ROWS, _gate("row['x'] * 2 == '11'")),
    ),
    _Case("gate, no memory", (("gate_expression_preview_memory_exhaustion", "blocking"),), _out_of_memory),
    _Case("statistics", ((_NUMERIC, "blocking"),), _csv(_TWO_ROWS, _statistics("rows"))),
    _Case("statistics, some rows", ((_NUMERIC, "warning"),), _partly_converted(_statistics("inbound"))),
    _Case("typed input", ((_DECLARED, "blocking"),), _csv(_TWO_ROWS, _typed("rows", "x"))),
    _Case("typed input, no plugin", ((_DECLARED, "blocking"),), _csv(_TWO_ROWS, _typed("rows", "x", plugin=None))),
    _Case("typed input, some rows", ((_DECLARED, "warning"),), _partly_converted(_typed("inbound", "x"))),
    _Case("more typed inputs than listed", ((_DECLARED, "blocking"),), _more_types_than_listed),
    _Case("too many sources", ((_INSPECTION, "blocking"),), _too_many_sources),
    _Case("no context", (("source_blob_unavailable", "blocking"),), lambda: _unavailable(with_context=False)),
    _Case("no file", (("source_blob_unavailable", "blocking"),), lambda: _unavailable(with_context=True)),
    _Case("wrong delimiter", ((_RESOLUTION, "blocking"),), _csv(_TWO_ROWS, delimiter=";;")),
    _Case("wrong schema", ((_RESOLUTION, "blocking"),), _csv(_TWO_ROWS, schema={"mode": "unknown"})),
    _Case(
        "wrong field mapping",
        ((_RESOLUTION, "blocking"),),
        _csv(_TWO_ROWS, schema={"mode": "fixed", "fields": ["x: str"]}, field_mapping={"x": 1}),
    ),
    _Case("header without a name", ((_RESOLUTION, "blocking"),), _csv(b"x,!!!\n1,a\n")),
    _Case("equal headers", (("csv_duplicate_headers", "blocking"),), _csv(b"x,x\n1,2\n")),
    _Case(
        "other headers",
        (("csv_source_blob_header_mismatch", "blocking"),),
        _csv(_TWO_ROWS, schema={"mode": "fixed", "fields": ["absent: str"]}),
    ),
    _Case(
        "undeclared CSV column",
        (("csv_fixed_schema_omits_observed_columns", "blocking"),),
        _csv(_TWO_ROWS, schema={"mode": "fixed", "fields": ["x: str"]}),
    ),
    _Case(
        "undeclared JSON field",
        (("csv_fixed_schema_omits_observed_columns", "blocking"),),
        _file(b'[{"x": 1, "y": 2}]', "json", "a.json", "application/json", schema={"mode": "fixed", "fields": ["x: int"]}),
    ),
    _Case(
        "undeclared JSON field, some rows",
        (("json_fixed_schema_sample_omits_fields", "warning"),),
        _file(b'[{"x": 1, "y": 2}, {"x": 1}]', "json", "a.json", "application/json", schema={"mode": "fixed", "fields": ["x: int"]}),
    ),
    _Case(
        "wrong JSON option",
        ((_INSPECTION, "blocking"),),
        _file(b'[{"x": 1}]', "json", "a.json", "application/json", format="unknown"),
    ),
    _Case(
        "link in a text",
        (("text_source_url_without_web_scrape", "warning"),),
        _file(b"https://example.com/a\n", "text", "a.txt", "text/plain", column="line"),
    ),
    _Case("advice on the file", (("source_inspection_warning", "info"),), _csv(b"x,y\n1\n")),
)


@pytest.mark.parametrize("case", _CASES, ids=[case.name for case in _CASES])
def test_the_response_admits_each_finding(case: _Case) -> None:
    findings = case.produce()
    assert set(case.finds) <= {(found["code"], found["severity"]) for found in findings}


@pytest.mark.parametrize(
    "produce",
    [
        _file(b'[{"only_in_rows": {"a": "only_in_rows"}}]', "json", "a.json", "application/json"),
        _file(b'[{"x": 1, "only_in_rows": 2}]', "json", "a.json", "application/json", schema={"mode": "fixed", "fields": ["x: int"]}),
        _file(
            b'[{"x": 1, "only_in_rows": 2}, {"x": 1}]', "json", "a.json", "application/json", schema={"mode": "fixed", "fields": ["x: int"]}
        ),
        _file(b'[{"only_in_rows": 1, "only_in_rows": 2}]', "unknown_plugin", "a.json", "application/json"),
        _file(b'{"only_in_rows": 1, "only_in_rows": 2}\n', "unknown_plugin", "a.jsonl", "application/x-ndjson"),
        _file(b"https://example.com/only_in_rows\n", "text", "a.txt", "text/plain", column="line"),
        _csv(b"x,only_in_rows\nonly_in_rows\n"),
        _csv(b"only_in_rows,2\n3,4\n5\n"),
        _csv(b"only_in_rows,only_in_rows\nonly_in_rows,2\n"),
    ],
    ids=[
        "nested_json",
        "undeclared_json",
        "undeclared_in_some_rows",
        "key_twice_other_plugin",
        "key_twice_lines",
        "link",
        "short_csv_row",
        "csv_without_header",
        "csv_duplicate",
    ],
)
def test_a_finding_on_the_source_repeats_nothing_from_its_rows(produce: Callable[[], Sequence[Mapping[str, object]]]) -> None:
    findings = produce()
    assert findings
    assert "only_in_rows" not in repr(findings)


def test_the_helper_refuses_a_finding_that_the_response_refuses() -> None:
    state, _blob = _source_and_blob(_TWO_ROWS)
    good, *_rest = _csv(_TWO_ROWS, _gate("row['x'] > 0"))()
    bad = {**good, "evidence_locator": {**good["evidence_locator"], "sample_row_index": None}}
    outcome = generation.ProofEvaluated((good, bad))
    with (
        patch("tests.helpers.source_proof.compute_proof_diagnostics", new=lambda _state, *, context: outcome),
        pytest.raises(FrameworkBugError, match="Unexpected null proof evidence"),
    ):
        checked_source_proof(state, context=None)


def test_the_cases_cover_every_finding_of_the_proof() -> None:
    warnings = {_GATE, _NUMERIC, _DECLARED, "json_fixed_schema_sample_omits_fields", "text_source_url_without_web_scrape"}
    listed = {pair for case in _CASES for pair in case.finds}
    assert listed == {(found["code"], found["severity"]) for case in _CASES for found in case.produce()}
    assert listed == {
        *((code, "blocking") for code in generation._BLOCKING_DIAGNOSTIC_CODES),
        *((code, "warning") for code in warnings),
        ("source_inspection_warning", "info"),
    }
