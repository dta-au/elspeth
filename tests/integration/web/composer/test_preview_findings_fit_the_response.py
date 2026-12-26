"""Every finding of the source proof can be handed out by ``preview_pipeline``.

The response contract admits no empty evidence besides the field and the
plugin, so a finding without a failed sample row has to leave the row out.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest

from elspeth.core.expression_parser import ExpressionParser
from elspeth.web.composer.discovery_response import admit_discovery_result
from elspeth.web.composer.state import CompositionState, NodeSpec, SourceSpec
from elspeth.web.composer.tools import generation
from elspeth.web.composer.tools._generation_responses import ProofDiagnostic
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from tests.helpers.session_fences import fenced_operation_context
from tests.helpers.tool_calls import execute_tool
from tests.integration.web.composer.test_csv_blob_header_mismatch import (
    _catalog,
    _insert_blob,
    _passing_runtime_preflight,
    _session_engine,
)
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


@dataclass(frozen=True)
class _Case:
    name: str
    finds: tuple[tuple[str, str], ...]
    produce: Callable[[], _Findings]


def _proof(state: CompositionState, blob: generation.ResolvedProofBlob | None) -> _Findings:
    result = generation.compute_proof_diagnostics(state, context=generation._AuthoritativeProofContext(resolve=lambda _: blob))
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
    result = generation.compute_proof_diagnostics(state, context=None)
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


_MANY = tuple(f"c{i}" for i in range(generation._MAX_DECLARED_INPUT_TYPE_DIAGNOSTICS + 1))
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
    _Case(
        "typed inputs over the limit",
        ((_INSPECTION, "blocking"),),
        _csv(f"{','.join(_MANY)}\n{','.join('1' * len(_MANY))}\n".encode(), _typed("rows", *_MANY)),
    ),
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
    for found in findings:
        ProofDiagnostic.model_validate(dict(found))


def test_the_cases_cover_every_finding_of_the_proof() -> None:
    warnings = {_GATE, _NUMERIC, _DECLARED, "json_fixed_schema_sample_omits_fields", "text_source_url_without_web_scrape"}
    assert {pair for case in _CASES for pair in case.finds} == {
        *((code, "blocking") for code in generation._BLOCKING_DIAGNOSTIC_CODES),
        *((code, "warning") for code in warnings),
        ("source_inspection_warning", "info"),
    }
