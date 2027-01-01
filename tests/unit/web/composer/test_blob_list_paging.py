"""Paged blob discovery keeps the existing visible payload and the inventory gap distinct."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import event

import elspeth.web.composer.pipeline_planner as planner
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.hint_projection import project_wire_result
from elspeth.web.composer.planner_authoring_aids import _SOURCE_CUSTODY_RULES
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.received_arguments import ReceivedToolArguments
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.wire_projection import _WIRE_TOOL_DEFS, decode_wire_arguments
from tests.unit.web.composer.test_admitted_arguments import _bind
from tests.unit.web.composer.test_blob_list_completeness_signal import (
    _ID_KEY,
    _INFORMATION_KEY,
    _KIND,
    _TOOLS,
    _add_session,
    _seed,
)
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, _session_engine_with_session, execute_tool

_FLAT = ToolContractDialect.NONE
_STRICT = ToolContractDialect.OPENAI_STRICT
_MAX_OFFSET = 2**53 - 1
_FIELDS = {
    "list_blobs": {"id", "created_at", "filename", "mime_type", "size_bytes", "status", "created_by", "creation_modality"},
    "list_composer_blobs": {"blob_id", "created_at", "filename", "mime_type", "size_bytes", "content_hash"},
}


@pytest.fixture
def session() -> Iterator[tuple[Any, str]]:
    engine, session_id = _session_engine_with_session()
    try:
        yield engine, session_id
    finally:
        engine.dispose()


def _dispatch(tool: str, session: tuple[Any, str], arguments: dict[str, Any], *, schema: bool = True) -> ToolResult:
    engine, session_id = session
    return execute_tool(
        tool,
        arguments,
        _empty_state(),
        _mock_catalog(),
        session_engine=engine,
        session_id=session_id,
        validate_arguments=schema,
        raise_schema_argument_errors=True,
    )


def _read(
    tool: str, session: tuple[Any, str], dialect: ToolContractDialect, raw: dict[str, Any], *, complete: bool
) -> tuple[list[str], str]:
    decoded = decode_wire_arguments(tool, dialect, raw)
    assert decoded.wire_conformant
    arguments = deep_thaw(decoded.semantic)
    result = _dispatch(tool, session, arguments)
    assert result.success and not result.affected_nodes
    admitted = admit_discovery_result(tool, result)
    call = planner._ParsedToolCall(call_id="page", name=tool, arguments=ReceivedToolArguments(arguments), raw_arguments=json.dumps(raw))
    projection = _bind(tool, arguments).admitted_arguments
    assert projection is not None
    assert planner._resolved_discovery_information_keys(tool, projection, admitted) == ((_INFORMATION_KEY[tool],) if complete else ())
    freeform = serialize_admitted_discovery_result(admitted)
    planned = planner._serialize_provider_discovery_result(call=call, result=admitted)
    visible = [project_wire_result(json.loads(wire), frozenset({tool}), tool, ToolResultVariant.COMPLETED) for wire in (freeform, planned)]
    data = deep_thaw(result.data)
    assert visible[0]["data"] == visible[1]["data"] == data
    if tool == "list_composer_blobs":
        assert set(data) == {"blobs"}
        data = data["blobs"]
    assert type(data) is list and len(data) <= 50
    assert all(set(row) == _FIELDS[tool] for row in data)
    assert all(datetime.fromisoformat(row["created_at"]).tzinfo == UTC for row in data)
    ids = [row[_ID_KEY[tool]] for row in data]
    if complete:
        assert all("post_call_hints" not in payload for payload in visible)
        return ids, ""
    (hint,) = visible[0]["post_call_hints"]
    assert visible[1]["post_call_hints"] == [hint]
    assert hint.startswith("Incomplete list: ")
    assert "prompt-" not in hint and all(blob_id not in hint for blob_id in ids)
    return ids, hint


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize("dialect", [_FLAT, _STRICT])
@pytest.mark.parametrize("count", [51, 100, 101])
def test_reach_oldest_file_using_only_the_visible_continuation(
    session: tuple[Any, str], tool: str, dialect: ToolContractDialect, count: int
) -> None:
    engine, session_id = session
    oldest_first = _seed(engine, session_id, count)
    _seed(engine, _add_session(engine), 3, first_second=900)
    raw = {"offset": None} if dialect is _STRICT else {}
    seen: list[str] = []
    for offset in range(0, count, 50):
        ids, hint = _read(tool, session, dialect, raw, complete=False)
        assert ids == oldest_first[::-1][offset : offset + 50]
        assert f"of {count} {_KIND[tool]}" in hint
        seen.extend(ids)
        if len(seen) < count:
            assert "End of list" not in hint
            assert "upload" not in hint.lower()
            (continuation,) = [part for part in hint.split("`") if part.startswith("{")]
            raw = json.loads(continuation)
            assert raw == {"offset": len(seen)}
        else:
            assert "End of list" in hint and '"offset"' not in hint
    assert seen == oldest_first[::-1]


@pytest.mark.parametrize("tool", _TOOLS)
def test_ties_straddle_a_page_boundary_after_session_and_status_filtering(session: tuple[Any, str], tool: str) -> None:
    engine, session_id = session
    descending = [str(UUID(int=index)) for index in range(52, 0, -1)]
    _seed(engine, session_id, 52, ids=descending, same_timestamp=True)
    pending = _seed(engine, session_id, 1, first_second=1, status="pending")
    _seed(engine, _add_session(engine), 2, first_second=2)
    expected = (pending if tool == "list_blobs" else []) + sorted(descending)
    for offset in (0, 1, 50):
        page, hint = _read(tool, session, _FLAT, {"offset": offset}, complete=False)
        assert page == expected[offset : offset + 50]
        assert f"of {len(expected)} {_KIND[tool]}" in hint
        if offset == 1:
            assert '{"offset": 51}' in hint


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize(("count", "offset"), [(0, 1), (3, 1), (3, 3), (3, 500), (3, _MAX_OFFSET)])
def test_nonzero_terminal_page_reports_exact_count_in_one_read_and_leaves_gap_open(
    session: tuple[Any, str], tool: str, count: int, offset: int
) -> None:
    engine, session_id = session
    seeded = _seed(engine, session_id, count)
    _seed(engine, _add_session(engine), 2)
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
        if "blobs" in statement.lower():
            statements.append(statement.lower())

    event.listen(engine, "after_cursor_execute", record)
    try:
        ids, hint = _read(tool, session, _FLAT, {"offset": offset}, complete=False)
    finally:
        event.remove(engine, "after_cursor_execute", record)
    assert ids == seeded[::-1][offset:]
    assert len(statements) == 1 and "count(" in statements[0] and "limit" in statements[0]
    assert f"of {count} {_KIND[tool]}" in hint and "End of list" in hint
    assert '"offset"' not in hint


@pytest.mark.parametrize("tool", _TOOLS)
def test_zero_default_and_strict_padding_are_equivalent(session: tuple[Any, str], tool: str) -> None:
    engine, session_id = session
    seeded = _seed(engine, session_id, 50)
    assert _WIRE_TOOL_DEFS[_STRICT][tool].strict_capable
    for dialect, raw in ((_FLAT, {}), (_STRICT, {"offset": None}), (_STRICT, {"offset": 0}), (_FLAT, {"offset": 0})):
        assert _read(tool, session, dialect, raw, complete=True) == (seeded[::-1], "")
    assert deep_thaw(decode_wire_arguments(tool, _STRICT, {"offset": None}).semantic) == {}
    assert deep_thaw(decode_wire_arguments(tool, _STRICT, {"offset": 0}).semantic) == {"offset": 0}
    assert not decode_wire_arguments(tool, _STRICT, {}).wire_conformant
    assert not decode_wire_arguments(tool, _FLAT, {"offset": None}).wire_conformant
    for schema in (False, True):
        with pytest.raises(ToolArgumentError):
            _dispatch(tool, session, {"offset": None}, schema=schema)


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize("dialect", [_FLAT, _STRICT])
def test_invalid_offsets_fail_schema_dispatch_and_the_binding(session: tuple[Any, str], tool: str, dialect: ToolContractDialect) -> None:
    malformed = [{"offset": value} for value in (True, False, -1, 1.0, 1.5, "50", _MAX_OFFSET + 1)]
    for raw in [*malformed, {"offset": 0, "limit": 100}, {"_elspeth_no_arguments": True}]:
        decoded = decode_wire_arguments(tool, dialect, raw)
        assert deep_thaw(decoded.semantic) == raw
        for schema in (False, True):
            with pytest.raises(ToolArgumentError):
                _dispatch(tool, session, deep_thaw(decoded.semantic), schema=schema)


@pytest.mark.parametrize("tool", _TOOLS)
def test_listing_offer_and_custody_guidance_teach_continuation_and_stop(tool: str) -> None:
    skill = (Path(planner.__file__).parent / "skills" / "pipeline_composer.md").read_text(encoding="utf-8")
    custody = next(rule for rule in _SOURCE_CUSTODY_RULES if "Incomplete list:" in rule)
    for dialect in (_FLAT, _STRICT):
        sent = _WIRE_TOOL_DEFS[dialect][tool].thawed_function()
        assert set(sent["parameters"]["properties"]) == {"offset"}
        assert "50" in sent["description"] and "Start at `offset` 0." in sent["description"]
    listing = skill.split("If the user says they uploaded", 1)[1].split("For a pipeline input", 1)[0]
    for passage in (listing, custody):
        assert "Incomplete list:" in passage
        assert "offset" in passage and "same" in passage and "End of list" in passage
