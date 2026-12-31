"""Check Composer integrity faults before and after the MCP SDK's call_tool decorator."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from mcp.server import Server
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, TextContent

from elspeth.composer_mcp import server as composer
from elspeth.composer_mcp.audit import events_sidecar_path, verify_events_sidecar_integrity
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult

type Handler = Callable[[str, dict[str, Any]], Awaitable[CallToolResult | list[TextContent]]]

_STOP = "Audit integrity failure. Inspect the session and audit records before restarting the Composer server."


async def _sdk_call(server: Server, name: str, **arguments: object) -> CallToolResult:
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
    result = (await server.request_handlers[CallToolRequest](request)).root
    assert isinstance(result, CallToolResult)
    return result


def _text(result: CallToolResult) -> str:
    (item,) = result.content
    assert isinstance(item, TextContent)
    return item.text


def _server(tmp_path: Path) -> tuple[Server, Handler]:
    # Observe the registered application callback without replacing the SDK's request handler.
    callbacks: list[Handler] = []
    register = Server.call_tool

    def capture(server: Server, *, validate_input: bool = True) -> Callable[[Handler], Handler]:
        decorate = register(server, validate_input=validate_input)

        def observe(callback: Handler) -> Handler:
            callbacks.append(callback)
            return decorate(callback)

        return observe

    data = tmp_path / "data"
    data.mkdir()
    with patch.object(Server, "call_tool", capture):
        server = composer._build_stdio_server(create_catalog_service(), tmp_path, data)
    (callback,) = callbacks
    return server, callback


async def _open(server: Server, scratch: Path) -> Path:
    result = await _sdk_call(server, "new_session")
    assert not result.isError
    body = json.loads(_text(result))
    assert body["success"] is True
    return events_sidecar_path(scratch, body["data"]["session_id"])


def _assert_crash(path: Path, name: str, fault: Exception) -> None:
    verify_events_sidecar_integrity(path)
    evidence = path.read_text(encoding="utf-8")
    assert "private diagnostic" not in evidence
    opened, row = [json.loads(line) for line in evidence.splitlines()]
    assert (opened["tool_name"], opened["status"]) == ("new_session", "success")
    assert (row["tool_name"], row["status"]) == (name, "plugin_crash")
    assert row["error_class"] == row["error_message"] == type(fault).__name__
    assert row["error_category"] is None
    assert row["version_before"] == opened["version_after"]
    assert row["version_after"] is row["result_canonical"] is row["result_hash"] is None
    assert row["display_result_variant"] == "substitution"
    assert "result_variant" not in row


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["application", "sdk"])
@pytest.mark.parametrize(("name", "target"), [("preview_pipeline", "validate_pipeline"), ("get_pipeline_state", "execute_tool")])
@pytest.mark.parametrize("grouped", [False, True], ids=["direct", "nested"])
async def test_integrity_fault_stops_tool_dispatch(tmp_path: Path, boundary: str, name: str, target: str, grouped: bool) -> None:
    server, callback = _server(tmp_path)
    sidecar = await _open(server, tmp_path)
    leaf = AuditIntegrityError("private diagnostic")
    fault: Exception = leaf
    if grouped:
        fault = ExceptionGroup("private diagnostic group", [ValueError("ordinary"), ExceptionGroup("nested", [leaf])])

    with patch.object(composer, target, side_effect=fault) as inject:
        if boundary == "application":
            with pytest.raises(composer._McpClientSafeToolError) as raised:
                await callback(name, {})
            assert raised.value.__cause__ is fault
            assert str(raised.value) == _STOP
        else:
            failed = await _sdk_call(server, name)
            assert failed.isError and _text(failed) == _STOP
    inject.assert_called_once()
    _assert_crash(sidecar, name, fault)

    (saved,) = tmp_path.glob("*.json")
    before = saved.read_bytes(), sidecar.read_bytes()
    with patch.object(composer, "_dispatch_tool") as dispatch:
        deleted = await _sdk_call(server, "delete_session", session_id=saved.stem)
        created = await _sdk_call(server, "new_session")
        dispatch.assert_not_called()
    for refused in (deleted, created):
        assert refused.isError and _text(refused) == _STOP
    assert (saved.read_bytes(), sidecar.read_bytes()) == before


@pytest.mark.asyncio
async def test_preview_in_preflight_cannot_dispatch_after_another_tool_stops_server(tmp_path: Path) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def preflight(_state: object) -> ValidationResult:
        started.set()
        await release.wait()
        return ValidationResult(
            is_valid=True,
            checks=[],
            errors=[],
            readiness=ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[]),
        )

    server = composer.create_server(create_catalog_service(), tmp_path, runtime_preflight=preflight, runtime_preflight_settings_hash="test")
    sidecar = await _open(server, tmp_path)
    preview = asyncio.create_task(_sdk_call(server, "preview_pipeline"))
    try:
        await asyncio.wait_for(started.wait(), timeout=60)
        with patch.object(composer, "execute_tool", side_effect=AuditIntegrityError("private diagnostic")):
            failed = await _sdk_call(server, "get_pipeline_state")
        assert failed.isError and _text(failed) == _STOP
    finally:
        with patch.object(composer, "_dispatch_tool") as dispatch:
            release.set()
            blocked = await preview
            dispatch.assert_not_called()
    assert blocked.isError and _text(blocked) == _STOP
    verify_events_sidecar_integrity(sidecar)
    _, failed_row, blocked_row = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()]
    assert (failed_row["tool_name"], blocked_row["tool_name"]) == ("get_pipeline_state", "preview_pipeline")
    for row in (failed_row, blocked_row):
        assert (row["status"], row["error_class"], row["result_canonical"]) == ("plugin_crash", "AuditIntegrityError", None)

    independent, _ = _server(tmp_path)
    healthy = await _sdk_call(independent, "get_pipeline_state")
    assert not healthy.isError and json.loads(_text(healthy))["success"] is True


@pytest.mark.asyncio
async def test_crash_recording_failure_cannot_reopen_server_or_replace_integrity_evidence(tmp_path: Path) -> None:
    server, callback = _server(tmp_path)
    await _open(server, tmp_path)
    original = AuditIntegrityError("private diagnostic")
    recording = OSError("private recorder diagnostic")
    with (
        patch.object(composer, "execute_tool", side_effect=original),
        patch.object(composer.JsonlEventRecorder, "record", side_effect=recording),
        pytest.raises(composer._McpClientSafeToolError) as raised,
    ):
        await callback("get_pipeline_state", {})
    assert str(raised.value) == _STOP
    assert raised.value.__cause__ is recording
    assert recording.__context__ is original
    refused = await _sdk_call(server, "new_session")
    assert refused.isError and _text(refused) == _STOP


@pytest.mark.asyncio
async def test_cancelled_tool_retains_cancellation_and_allows_later_calls(tmp_path: Path) -> None:
    server, _ = _server(tmp_path)
    sidecar = await _open(server, tmp_path)
    cancellation = asyncio.CancelledError()
    with patch.object(composer, "execute_tool", side_effect=cancellation), pytest.raises(asyncio.CancelledError) as raised:
        await _sdk_call(server, "get_pipeline_state")
    assert raised.value is cancellation
    response = await _sdk_call(server, "get_pipeline_state")
    assert not response.isError
    verify_events_sidecar_integrity(sidecar)
    _, cancelled, success = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()]
    assert (cancelled["status"], success["status"]) == ("cancelled", "success")


@pytest.mark.asyncio
@pytest.mark.parametrize("grouped", [False, True], ids=["direct", "nested"])
async def test_ordinary_preview_failure_allows_another_call(tmp_path: Path, grouped: bool) -> None:
    server, _ = _server(tmp_path)
    sidecar = await _open(server, tmp_path)
    fault: Exception = RuntimeError("private diagnostic")
    if grouped:
        fault = ExceptionGroup("private diagnostic group", [ValueError("ordinary"), ExceptionGroup("nested", [fault])])
    with patch.object(composer, "validate_pipeline", side_effect=fault) as inject:
        failed = await _sdk_call(server, "preview_pipeline")
    inject.assert_called_once()
    _assert_crash(sidecar, "preview_pipeline", fault)
    assert failed.isError and _text(failed) == f"Tool error: {type(fault).__name__}"

    response = await _sdk_call(server, "get_pipeline_state")
    assert not response.isError and json.loads(_text(response))["success"] is True
    verify_events_sidecar_integrity(sidecar)
    _, _, follow_up = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()]
    assert (follow_up["tool_name"], follow_up["status"]) == ("get_pipeline_state", "success")
