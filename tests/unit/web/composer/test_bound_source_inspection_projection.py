"""Model-facing source inspection follows an admitted bound CSV interpretation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.source_inspection import (
    BOUND_CSV_SETTINGS_CONFLICT_WARNING,
    BOUND_CSV_SETTINGS_INVALID_WARNING,
    UNBOUND_CSV_LABEL_WARNING,
)
from elspeth.web.composer.state import CompositionState, SourceSpec
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, execute_tool
from tests.unit.web.sessions.test_import_source_binding_prompt_file import _Env

BOUND_VALUE = "PRIVATE-BOUND-FIRST-RECORD"
BOUND_HOST = "private-bound.example"
JSON_KEY = "ORDINARY-JSON-LABEL"


def _source(blob: Any, **options: Any) -> SourceSpec:
    return SourceSpec(
        plugin="csv",
        on_success="main",
        on_validation_failure="discard",
        options={
            "blob_ref": str(blob.id),
            "path": blob.storage_path,
            "schema": {"mode": "observed"},
            **options,
        },
    )


def _inspect(env: _Env, session_id: UUID, blob: Any, state: CompositionState) -> tuple[str, dict[str, Any]]:
    with fenced_operation_context(env.service._engine, str(session_id)) as context:
        result = execute_tool(
            "inspect_source",
            {"blob_id": str(blob.id)},
            state,
            _mock_catalog(),
            data_dir=str(env.data_dir),
            session_engine=env.service._engine,
            session_id=str(session_id),
            session_operation_context=context,
            session_operation_authority=env.service.session_operation_authority,
        )
    assert result.success is True, result.validation.errors
    answer = serialize_admitted_discovery_result(admit_discovery_result("inspect_source", result))
    return answer, json.loads(answer)["data"]


@pytest.mark.asyncio
async def test_bound_columns_hide_file_labels_over_the_whole_answer(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    session_id = await env.session()
    blob = await env.upload(
        session_id,
        "rows.csv",
        f"{BOUND_VALUE}|https://{BOUND_HOST}/private\nother|value\n".encode(),
        "text/csv",
    )
    state = (
        _empty_state()
        .with_source(_source(blob))
        .with_named_source(
            "named",
            _source(blob, columns=["left", "right"], delimiter="|", skip_rows=0, encoding="utf-8"),
        )
    )

    answer, data = _inspect(env, session_id, blob, state)

    assert BOUND_VALUE not in answer and BOUND_HOST not in answer
    assert data["observed_column_count"] == 2
    assert data["observed_headers"] is None
    assert data["runtime_headers"] is None
    assert data["field_name_mapping"] is None
    assert set(data["inferred_types"] or {}) == {"left", "right"}
    assert data["url_candidates"] is None
    assert data["url_candidate_count"] == 1


@pytest.mark.asyncio
async def test_unbound_first_record_remains_visible_with_exact_explanation(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    session_id = await env.session()
    blob = await env.upload(
        session_id,
        "unbound.csv",
        f"{BOUND_VALUE},right\nother,value\n".encode(),
        "text/csv",
    )

    answer, data = _inspect(env, session_id, blob, _empty_state())

    assert BOUND_VALUE in answer
    assert UNBOUND_CSV_LABEL_WARNING in data["warnings"]


@pytest.mark.asyncio
async def test_json_object_keys_remain_names(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    session_id = await env.session()
    blob = await env.upload(session_id, "object.json", json.dumps({JSON_KEY: 1}).encode(), "application/json")

    answer, data = _inspect(env, session_id, blob, _empty_state())

    assert JSON_KEY in answer
    assert data["observed_headers"] == [JSON_KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state_kind", "expected_warning"),
    [
        ("conflicting", BOUND_CSV_SETTINGS_CONFLICT_WARNING),
        ("malformed", BOUND_CSV_SETTINGS_INVALID_WARNING),
    ],
)
async def test_unusable_bound_settings_return_count_only(
    tmp_path: Path,
    state_kind: str,
    expected_warning: str,
) -> None:
    env = _Env(tmp_path)
    session_id = await env.session()
    blob = await env.upload(
        session_id,
        "ambiguous.csv",
        f"{BOUND_VALUE},right\nother,value\n".encode(),
        "text/csv",
    )
    if state_kind == "conflicting":
        state = (
            _empty_state()
            .with_source(_source(blob, columns=["left", "right"]))
            .with_named_source("other", _source(blob, columns=["first", "second"]))
        )
    else:
        state = _empty_state().with_source(_source(blob, columns=7))

    answer, data = _inspect(env, session_id, blob, state)

    assert BOUND_VALUE not in answer
    assert data["observed_column_count"] == 2
    assert data["observed_headers"] is None
    assert data["runtime_headers"] is None
    assert data["field_name_mapping"] is None
    assert data["inferred_types"] is None
    assert expected_warning in data["warnings"]


@pytest.mark.asyncio
async def test_disagreeing_bound_column_counts_return_null(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    session_id = await env.session()
    blob = await env.upload(session_id, "ambiguous.csv", b"a,b,c\n1,2,3\n", "text/csv")
    state = (
        _empty_state()
        .with_source(_source(blob, columns=["left", "right"]))
        .with_named_source("other", _source(blob, columns=["first", "second", "third"]))
    )

    _answer, data = _inspect(env, session_id, blob, state)

    assert data["observed_column_count"] is None
    assert BOUND_CSV_SETTINGS_CONFLICT_WARNING in data["warnings"]
