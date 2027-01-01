from __future__ import annotations

from contextlib import suppress
from pathlib import Path

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams

import elspeth.composer_mcp.server as server_module
from elspeth.composer_mcp.server import create_server
from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.web.dependencies import create_catalog_service

_UNAVAILABLE = {"_arguments_unavailable": "evidence_not_completed"}


class _Recorder:
    def __init__(self) -> None:
        self.invocations: list[ComposerToolInvocation] = []

    def record(self, invocation: ComposerToolInvocation) -> None:
        self.invocations.append(invocation)

    def resolve_session(self, _session_id: str) -> None:
        pass


async def _call(
    tmp_path: Path, recorder: _Recorder, arguments: dict[str, object], *, name: str = "list_sessions"
) -> ComposerToolInvocation:
    server = create_server(
        create_catalog_service(),
        tmp_path,
        recorder=recorder,
        runtime_preflight=None,
        runtime_preflight_settings_hash=None,
    )
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
    with suppress(Exception):
        await server.request_handlers[CallToolRequest](request)
    (invocation,) = recorder.invocations
    assert type(invocation) is ComposerToolInvocation
    return invocation


@pytest.mark.asyncio
async def test_argument_check_fault_records_only_the_value_free_initial_form(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder()

    def fail_check(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected argument check fault")

    monkeypatch.setattr(server_module, "require_no_credential_material_for_tool", fail_check)
    invocation = await _call(tmp_path, recorder, {"ordinary": "unprojected value"})

    assert invocation.arguments_canonical == canonical_json(_UNAVAILABLE)
    assert invocation.arguments_hash == stable_hash(_UNAVAILABLE)
    assert "unprojected value" not in invocation.arguments_canonical


@pytest.mark.asyncio
async def test_refusal_record_fault_keeps_the_value_free_initial_form(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder()
    original = server_module.canonical_json

    def fail_refusal(value: object) -> str:
        if type(value) is dict and value.get("_redaction_status") == "invalid_tool_arguments":
            raise RuntimeError("injected refusal record fault")
        return original(value)

    monkeypatch.setattr(server_module, "canonical_json", fail_refusal)
    invocation = await _call(tmp_path, recorder, {"ordinary": "AKIA" + "A" * 16})

    assert invocation.arguments_canonical == canonical_json(_UNAVAILABLE)
    assert invocation.arguments_hash == stable_hash(_UNAVAILABLE)
    assert "AKIA" not in invocation.arguments_canonical


@pytest.mark.asyncio
async def test_record_projection_limit_does_not_refuse_an_accepted_call(tmp_path: Path) -> None:
    recorder = _Recorder()
    value = "ordinary" * 160_000
    invocation = await _call(tmp_path, recorder, {"patch": {"description": value}}, name="set_metadata")

    assert invocation.status is ComposerToolStatus.SUCCESS
    assert invocation.arguments_canonical == canonical_json(_UNAVAILABLE)
    assert value[:100] not in invocation.arguments_canonical


@pytest.mark.asyncio
async def test_deep_mcp_arguments_are_an_argument_error_with_value_free_evidence(tmp_path: Path) -> None:
    recorder = _Recorder()
    value: object = "ordinary-deep-value"
    for _ in range(70):
        value = [value]
    invocation = await _call(tmp_path, recorder, {"patch": {"description": value}}, name="set_metadata")

    assert invocation.status is ComposerToolStatus.ARG_ERROR
    assert invocation.error_category is ToolArgumentErrorCategory.WIRE_JSON_BOUNDS
    assert "ordinary-deep-value" not in invocation.arguments_canonical
