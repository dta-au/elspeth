"""Every answer of a session tool has exactly the shape its response type declares."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, TextContent
from pydantic import JsonValue, TypeAdapter, ValidationError

from elspeth.composer_mcp.server import (
    SESSION_TOOL_RESPONSES,
    SessionCheckoutMismatchResponse,
    _dispatch_session_tool,
    create_server,
)
from elspeth.composer_mcp.session import SessionCheckout, SessionManager
from elspeth.composer_mcp.session_tools import SESSION_TOOL_EFFECTS, SESSION_TOOL_NAMES, SessionToolEffect
from elspeth.contracts.declaration_contracts import resolve_payload_schema_key_sets
from elspeth.web.composer.state import CompositionState, OutputSpec
from tests.unit.composer_mcp.test_server import _empty_state, _mock_catalog, _valid_state_with_no_edge_contracts


def _admits(shape: type, answer: object) -> bool:
    """Exact in both directions at every depth: a key the type does not declare is dropped, so the values differ."""
    try:
        return bool(TypeAdapter(shape).validate_python(answer) == answer)
    except ValidationError:
        return False


def _shape_of(tool: str, answer: dict[str, Any]) -> type:
    (shape,) = [shape for shape in SESSION_TOOL_RESPONSES[tool] if _admits(shape, answer)]
    return shape


def _store(manager: SessionManager, state: CompositionState) -> str:
    session_id, _ = manager.new_session(name="stored")
    manager.save_if_current(session_id, state, expected_token=None)
    return session_id


def test_every_session_tool_answers_in_its_declared_shape(tmp_path: Path) -> None:
    valid = _valid_state_with_no_edge_contracts()
    sink = valid.outputs[0]
    uncontrolled = OutputSpec(sink.name, sink.plugin, {"path": "outputs/out.csv", "schema": {"mode": "observed"}}, sink.on_write_failure)
    manager = SessionManager(tmp_path)
    ready = _store(manager, valid)
    refused = _store(manager, valid.with_output(uncontrolled))
    server = create_server(_mock_catalog(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    seen: list[tuple[str, type, dict[str, Any]]] = []

    async def call(tool: str, arguments: dict[str, object]) -> dict[str, Any]:
        request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=tool, arguments=arguments))
        response = await server.request_handlers[CallToolRequest](request)
        result = response.root
        assert isinstance(result, CallToolResult)
        (block,) = result.content
        assert isinstance(block, TextContent)
        answer: dict[str, Any] = json.loads(block.text)
        seen.append((tool, _shape_of(tool, answer), answer))
        return answer

    async def session() -> None:
        first = (await call("new_session", {"name": "first"}))["data"]["session_id"]
        assert (await call("generate_yaml", {}))["validation"]["is_valid"] is False
        assert (await call("save_session", {"session_id": first}))["success"] is True
        assert (await call("save_session", {"session_id": ready}))["active_session_id"] == first
        assert (await call("load_session", {"session_id": "0" * 12}))["success"] is False
        assert (await call("load_session", {"session_id": refused}))["success"] is True
        assert "collision_policy" in (await call("generate_yaml", {}))["error"]
        assert (await call("load_session", {"session_id": ready}))["success"] is True
        assert "csv" in (await call("generate_yaml", {}))["data"]
        listed = (await call("list_sessions", {}))["data"]["sessions"]
        assert {row["session_id"] for row in listed} == {first, ready, refused}
        assert (await call("delete_session", {"session_id": first}))["success"] is True
        assert (await call("delete_session", {"session_id": first}))["success"] is False

    asyncio.run(session())
    assert SESSION_TOOL_RESPONSES.keys() == SESSION_TOOL_NAMES
    assert {(tool, shape) for tool, shape, _ in seen} == {
        (tool, shape) for tool, shapes in SESSION_TOOL_RESPONSES.items() for shape in shapes
    }
    for tool, shapes in SESSION_TOOL_RESPONSES.items():
        for shape in shapes:
            answers = [answer.keys() for name, found, answer in seen if name == tool and found is shape]
            required, optional = resolve_payload_schema_key_sets(shape)
            # Each declared key was sent, and each optional one was also left out.
            assert set().union(*answers) == required | optional
            assert set.intersection(*(set(keys) for keys in answers)) == required


def test_an_undeclared_or_missing_key_is_not_admitted() -> None:
    answer: dict[str, Any] = {"success": True, "data": {"session_id": "0" * 12}, "state": _empty_state().to_dict()}
    lookup = _shape_of("load_session", answer)
    assert _admits(lookup, answer)
    assert not _admits(lookup, {**answer, "extra": 1})
    assert not _admits(lookup, {**answer, "data": {**answer["data"], "extra": 1}})
    assert not _admits(lookup, {key: value for key, value in answer.items() if key != "state"})
    with pytest.raises(ValueError, match="unpack"):
        _shape_of("load_session", {"success": True, "data": answer["data"]})
    with pytest.raises(ValueError, match="unpack"):
        _shape_of("delete_session", answer)
    for tool in ("load_session", "delete_session"):
        with pytest.raises(ValueError, match="unpack"):
            _shape_of(tool, {"success": False, "error": "missing", "state": answer["state"]})
    with pytest.raises(ValueError, match="unpack"):
        _shape_of("save_session", {"success": False, "error": "no reason"})
    assert SessionCheckoutMismatchResponse in SESSION_TOOL_RESPONSES["save_session"]


@pytest.mark.parametrize("tool", sorted(SESSION_TOOL_NAMES))
def test_every_session_tool_changes_what_it_declares_and_nothing_else(tmp_path: Path, tool: str) -> None:
    manager = SessionManager(tmp_path)
    other = _store(manager, _valid_state_with_no_edge_contracts())
    current, stored = manager.new_session(name="current")
    token = manager.save_if_current(current, stored, expected_token=None).token
    # The draft holds an edit that is not on disk yet, so that a save has something to write.
    draft = _valid_state_with_no_edge_contracts().with_metadata({"name": "Edited"})
    checkout: list[SessionCheckout | None] = [SessionCheckout(current, draft, token)]
    selected = {"save_session": current, "load_session": other, "delete_session": other}
    arguments: dict[str, JsonValue] = {"session_id": selected[tool]} if tool in selected else {}

    def saved() -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    before = saved()
    assert before
    assert _dispatch_session_tool(tool, arguments, draft, manager, checkout)["success"] is True
    (after,) = checkout
    assert after is not None
    assert SessionToolEffect(saved_sessions=saved() != before, draft=after.state != draft) == SESSION_TOOL_EFFECTS[tool]
    assert SESSION_TOOL_EFFECTS.keys() == SESSION_TOOL_NAMES
