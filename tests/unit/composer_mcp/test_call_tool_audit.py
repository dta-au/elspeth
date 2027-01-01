"""Audit-before-return invariant tests for composer_mcp/server.py call_tool.

Pins the structural guarantee that the try/finally envelope around the
dispatch ALWAYS records before the coroutine yields, on every exit path
(SUCCESS / FAILED / ARG_ERROR / PLUGIN_CRASH / CANCELLED).
Mirrors AuditedLLMClient pattern.

If a future refactor replaces try/finally with try/except, these tests
are the canary that catches the regression.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError

from elspeth.composer_mcp.audit import events_sidecar_path, verify_events_sidecar_integrity
from elspeth.composer_mcp.server import _build_tool_defs, create_server
from elspeth.composer_mcp.session import SessionManager
from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.composer_result_origin import ToolResultVariant
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.discovery_response import admit_discovery_result, serialize_admitted_discovery_result
from elspeth.web.composer.hint_projection import project_wire_result
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.tool_calls import execute_tool
from tests.unit.web.composer.test_state_response_contracts import state_cases


class _ProbeRecorder:
    """Captures every invocation in a list for inspection."""

    def __init__(self) -> None:
        self.invocations: list[ComposerToolInvocation] = []

    def record(self, invocation: ComposerToolInvocation) -> None:
        self.invocations.append(invocation)

    def resolve_session(self, session_id: str) -> None:
        return


class _StrictPreflightProbe(BaseModel):
    model_config = ConfigDict(strict=True)

    enabled: bool


def _empty_state_dict() -> dict[str, object]:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    ).to_dict()


def _preflight_validation_error() -> PydanticValidationError:
    try:
        _StrictPreflightProbe.model_validate({"enabled": "yes"})
    except PydanticValidationError as exc:
        return exc
    raise AssertionError("strict preflight probe unexpectedly accepted a string bool")


def _call_handler(handlers, name: str, arguments: dict):
    from mcp.types import CallToolRequest, CallToolRequestParams

    req = CallToolRequest(
        method="tools/call",
        params=CallToolRequestParams(name=name, arguments=arguments),
    )
    return handlers[CallToolRequest](req)


def _valid_csv_output_args() -> dict[str, object]:
    return {
        "sink_name": "main",
        "plugin": "csv",
        "options": {
            "path": "outputs/out.csv",
            "schema": {"mode": "observed"},
            "mode": "write",
            "collision_policy": "auto_increment",
        },
        "on_write_failure": "discard",
    }


def _assert_tool_argument_error_response_and_audit(response, probe: _ProbeRecorder, *, tool_name: str, invocation_index: int = 0) -> None:
    call_result = response.root
    assert call_result.isError is True
    text = call_result.content[0].text
    body = json.loads(text)
    assert text == json.dumps(body)
    assert list(body)[:3] == ["success", "error_code", "error"]
    assert body["success"] is False and body["error_code"] == "schema_validation"
    assert body["error"] == f"Tool '{tool_name}' arguments do not match the declared schema."
    assert body["validation_errors"] and "isError" not in body and "error_category" not in body

    inv = probe.invocations[invocation_index]
    assert inv.status == ComposerToolStatus.ARG_ERROR
    assert inv.tool_name == tool_name
    assert inv.error_class == "ToolArgumentError"
    assert inv.error_message == "ToolArgumentError"
    assert inv.version_after is None
    assert inv.result_canonical == canonical_json(body)
    assert inv.result_hash == stable_hash(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["full", "blob_full"])
async def test_full_diagnostic_read_matches_web_and_preserves_saved_state(tmp_path: Path, case: str) -> None:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    web_catalog = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    probe = _ProbeRecorder()
    server = create_server(catalog, tmp_path, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
    manager = SessionManager(tmp_path)
    saved_id, _ = manager.new_session()
    state, _ = state_cases()[case]
    path = manager.save(saved_id, state)
    saved_bytes = path.read_bytes()
    checkout = manager.checkout(saved_id)

    loaded = await _call_handler(server.request_handlers, "load_session", {"session_id": saved_id})
    assert not loaded.root.isError and json.loads(loaded.root.content[0].text)["success"]

    for args, requested in (({}, None), ({"component": ""}, ""), ({"component": " ALL "}, " ALL ")):
        mcp = await _call_handler(server.request_handlers, "get_pipeline_state", args)
        assert not mcp.root.isError
        response = json.loads(mcp.root.content[0].text)
        web = execute_tool("get_pipeline_state", args, checkout.state, web_catalog, plugin_snapshot=snapshot, validate_arguments=True)
        web_response = json.loads(serialize_admitted_discovery_result(admit_discovery_result("get_pipeline_state", web)))
        assert response["success"] and web_response["success"]
        assert json.dumps(response["data"]) == json.dumps(web_response["data"])
        assert list(response["data"]) == ["sources", "nodes", "outputs", "edges", "metadata", "inspection"]
        assert [node["id"] for node in response["data"]["nodes"]] == ["t1", "batch"]
        assert response["data"]["outputs"][0]["sink_name"] == "out"
        assert response["data"]["outputs"][0]["description"] is None
        assert response["data"]["edges"][0]["label"] is None
        assert response["data"]["inspection"] == {
            "requested_component": requested,
            "resolved_component": "full",
            "accepted_full_state_aliases": ["", "full", "all", "pipeline"],
        }
        expected_state = checkout.state.to_dict()
        invocation = probe.invocations[-1]
        assert invocation.status is ComposerToolStatus.SUCCESS
        if case == "blob_full":
            stored_options = expected_state["sources"]["source"]["options"]
            original_path = stored_options["path"]
            assert original_path == "/internal/blobs/session/data.csv"
            assert original_path in saved_bytes.decode()
            stored_options["path"] = "<redacted-blob-source-path>"
            assert response["data"]["sources"]["source"]["options"]["path"] == stored_options["path"]
            assert original_path not in mcp.root.content[0].text
            assert invocation.result_canonical is not None and original_path not in invocation.result_canonical
        assert response["state"] == expected_state
        assert response["state"]["outputs"][0]["name"] == "out"
        assert "description" not in response["state"]["outputs"][0]
        assert response["version"] == web_response["version"] == checkout.state.version

    args_with_null = {"component": None}
    rejected = await _call_handler(server.request_handlers, "get_pipeline_state", args_with_null)
    assert rejected.root.isError and probe.invocations[-1].status == ComposerToolStatus.ARG_ERROR
    with pytest.raises(ToolArgumentError):
        execute_tool(
            "get_pipeline_state",
            args_with_null,
            checkout.state,
            web_catalog,
            plugin_snapshot=snapshot,
            validate_arguments=True,
            raise_schema_argument_errors=True,
        )
    assert path.read_bytes() == saved_bytes and manager.checkout(saved_id) == checkout


@pytest.mark.asyncio
async def test_assistance_wire_and_mcp_audit_keep_the_restored_state_version(tmp_path: Path) -> None:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    policy_catalog = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    probe = _ProbeRecorder()
    server = create_server(catalog, tmp_path, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
    manager = SessionManager(tmp_path)
    session_id, _ = manager.new_session()
    state = CompositionState.from_dict({**_empty_state_dict(), "version": 17})
    manager.save(session_id, state)

    loaded = await _call_handler(server.request_handlers, "load_session", {"session_id": session_id})
    assert not loaded.root.isError and json.loads(loaded.root.content[0].text)["success"]

    name = "get_plugin_assistance"
    args = {"plugin_type": "transform", "plugin_name": "passthrough"}
    mcp = await _call_handler(server.request_handlers, name, args)
    assert not mcp.root.isError
    wire = json.loads(mcp.root.content[0].text)
    web = execute_tool(name, args, state, policy_catalog, plugin_snapshot=snapshot, validate_arguments=True)
    assert web.success and web.updated_state is state
    disclosed = json.loads(serialize_admitted_discovery_result(admit_discovery_result(name, web)))
    offered = frozenset(definition["name"] for definition in _build_tool_defs())
    projected = project_wire_result(disclosed, offered, name, ToolResultVariant.COMPLETED)
    assert wire == {**projected, "state": state.to_dict()}
    assert type(wire["version"]) is type(disclosed["version"]) is int
    assert wire["version"] == disclosed["version"] == 17

    invocation = probe.invocations[-1]
    assert invocation.status is ComposerToolStatus.SUCCESS
    assert invocation.tool_name == name and invocation.version_before == invocation.version_after == 17
    canonical = json.dumps(wire, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert invocation.result_canonical == canonical
    assert invocation.result_hash == hashlib.sha256(canonical.encode()).hexdigest()


@pytest.mark.asyncio
async def test_success_path_records_before_return() -> None:
    """Successful dispatch must produce exactly one SUCCESS invocation."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        await _call_handler(server.request_handlers, "new_session", {"name": "AuditTest"})
    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.SUCCESS
    assert inv.tool_name == "new_session"
    assert inv.error_class is None
    # Latency is non-negative; started_at <= finished_at.
    assert inv.latency_ms >= 0
    assert inv.started_at <= inv.finished_at


@pytest.mark.asyncio
async def test_arg_error_path_records_before_return() -> None:
    """Bad LLM args must record ARG_ERROR before the CallToolResult is returned."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        response = await _call_handler(server.request_handlers, "load_session", {"session_id": "NOT_HEX"})
    assert response.root.isError is True
    assert "session_id" in response.root.content[0].text
    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.ARG_ERROR
    assert inv.tool_name == "load_session"
    assert inv.error_class == "ToolArgumentError"
    assert inv.error_message == "ToolArgumentError"
    # ARG_ERROR ⇒ version_after is None (the dispatch did not complete).
    assert inv.version_after is None


@pytest.mark.asyncio
async def test_composer_tool_schema_validation_is_enforced_without_audit_hash() -> None:
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        response = await _call_handler(
            server.request_handlers,
            "get_pipeline_state",
            {"unexpected": "secret-value"},
        )

    _assert_tool_argument_error_response_and_audit(
        response,
        probe,
        tool_name="get_pipeline_state",
    )


@pytest.mark.asyncio
async def test_schema_invalid_collision_violation_records_arg_error_before_handler() -> None:
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        with patch("elspeth.composer_mcp.server.execute_tool") as mock_execute:
            response = await _call_handler(
                server.request_handlers,
                "set_output",
                {
                    "sink_name": "main",
                    "plugin": "csv",
                    "options": {
                        "path": "outputs/out.csv",
                        "schema": {"mode": "observed"},
                        "mode": "write",
                    },
                    "on_write_failure": "discard",
                    "unexpected": "schema-invalid",
                },
            )

    mock_execute.assert_not_called()
    assert len(probe.invocations) == 1
    _assert_tool_argument_error_response_and_audit(
        response,
        probe,
        tool_name="set_output",
    )


@pytest.mark.asyncio
async def test_invalid_preview_args_do_not_run_runtime_preflight_or_handler() -> None:
    catalog = create_catalog_service()
    preflight_calls = 0

    async def probing_preflight(_state) -> object:
        nonlocal preflight_calls
        preflight_calls += 1
        return object()

    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(
            catalog,
            scratch,
            recorder=probe,
            runtime_preflight=probing_preflight,
            runtime_preflight_settings_hash="settings-hash",
        )
        with patch("elspeth.composer_mcp.server.execute_tool") as mock_execute:
            response = await _call_handler(
                server.request_handlers,
                "preview_pipeline",
                {"unexpected": "schema-invalid"},
            )

    assert preflight_calls == 0
    mock_execute.assert_not_called()
    assert len(probe.invocations) == 1
    _assert_tool_argument_error_response_and_audit(
        response,
        probe,
        tool_name="preview_pipeline",
    )


@pytest.mark.parametrize("bad_name", [123, {"x": "y"}])
@pytest.mark.asyncio
async def test_new_session_rejects_non_string_name_as_arg_error(bad_name: object) -> None:
    """new_session.name must match the advertised MCP string schema.

    The closed-root schema gate refuses it before the handler, so the client
    sees the generic S-gate text (as for every composer tool), not the
    handler's own "'name' must be a string".
    """
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        response = await _call_handler(server.request_handlers, "new_session", {"name": bad_name})
        session_files = list(scratch.glob("*.json"))

    assert response.root.isError is True
    _assert_tool_argument_error_response_and_audit(response, probe, tool_name="new_session")
    assert session_files == []
    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.ARG_ERROR
    assert inv.tool_name == "new_session"
    assert inv.error_class == "ToolArgumentError"
    assert inv.error_category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    assert inv.error_message == "ToolArgumentError"
    assert inv.version_after is None


@pytest.mark.asyncio
async def test_arg_error_payload_recorded_for_audit_replay() -> None:
    """ARG_ERROR records carry result_canonical with the structured error
    payload so an auditor can replay what the LLM saw."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        response = await _call_handler(server.request_handlers, "load_session", {"session_id": "NOT_HEX"})
    assert response.root.isError is True
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.ARG_ERROR
    # H4 fix: result_canonical mirrors what the LLM saw.
    assert inv.result_canonical is not None
    payload = json.loads(response.root.content[0].text)
    assert inv.error_category is ToolArgumentErrorCategory.SEMANTIC_RULE
    assert payload["success"] is False and payload["error_code"] == "semantic_rule"
    assert "'session_id' must be a 12-character lowercase hex string, got invalid_session_id" in payload["error"]
    assert "NOT_HEX" not in inv.result_canonical
    assert inv.result_canonical == canonical_json(payload) and inv.result_hash == stable_hash(payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt_code", [False, True])
async def test_reflectively_corrupted_tool_argument_error_is_safe_in_mcp_and_audit(corrupt_code: bool) -> None:
    """Display fields project safely. A corrupt required classification fails closed."""
    canary = "MCP_TOOL_ARGUMENT_PRIVATE_CANARY_sk_live_4Nf7_/etc/private"
    exc = ToolArgumentError(
        argument="session_id",
        expected="a 12-character lowercase hex string",
        actual_type="invalid_session_id",
        code="semantic_rule",
    )
    for name in ("_safe_argument", "_safe_expected", "_safe_actual_type"):
        BaseException.__setattr__(exc, name, canary)
    if corrupt_code:
        BaseException.__setattr__(exc, "_safe_code", canary)
    BaseException.__setattr__(exc, "_tool_argument_error_sealed", False)

    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        probe = _ProbeRecorder()
        server = create_server(catalog, Path(td), recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        with patch("elspeth.composer_mcp.server._dispatch_tool", side_effect=exc):
            response = await _call_handler(server.request_handlers, "load_session", {"session_id": "bad"})

    response_text = response.root.content[0].text
    audit_text = probe.invocations[0].result_canonical
    assert canary not in response_text
    assert canary not in repr(probe.invocations[0])
    if corrupt_code:
        assert probe.invocations[0].status is ComposerToolStatus.PLUGIN_CRASH
        assert probe.invocations[0].error_class == "FrameworkBugError"
        assert audit_text is None
        return
    assert probe.invocations[0].status is ComposerToolStatus.ARG_ERROR
    assert audit_text is not None
    assert canary not in audit_text


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        pytest.param("load_session", {"session_id": "abc", "stray": True}, id="extra-key"),
        pytest.param("delete_session", {"session_id": 5}, id="wrong-type"),
        pytest.param("save_session", {}, id="missing-required"),
        pytest.param("list_sessions", {"filter": "all"}, id="closed-empty-root"),
    ],
)
@pytest.mark.asyncio
async def test_session_tool_arguments_are_held_to_the_closed_root_schema(tool_name: str, arguments: dict[str, object]) -> None:
    """The six MCP session tools are admitted by their advertised closed schema, like the composer tools.

    The handler is never reached: the refusal is an ARG_ERROR with the
    ``schema_shape`` category, the same as a composer tool's S failure.
    """
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        probe = _ProbeRecorder()
        server = create_server(catalog, Path(td), recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        with patch("elspeth.composer_mcp.server._dispatch_session_tool", side_effect=AssertionError("handler reached")) as dispatch:
            response = await _call_handler(server.request_handlers, tool_name, arguments)

    dispatch.assert_not_called()
    assert response.root.isError is True
    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.ARG_ERROR
    assert (inv.error_class, inv.error_category) == ("ToolArgumentError", ToolArgumentErrorCategory.SCHEMA_SHAPE)


@pytest.mark.asyncio
async def test_conforming_session_tool_arguments_reach_the_handler() -> None:
    """Control: a conforming session-tool call is admitted and dispatched."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        probe = _ProbeRecorder()
        server = create_server(catalog, Path(td), recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        with patch("elspeth.composer_mcp.server._dispatch_session_tool", return_value={"success": True, "data": []}) as dispatch:
            await _call_handler(server.request_handlers, "list_sessions", {})

    dispatch.assert_called_once()
    assert probe.invocations[0].status == ComposerToolStatus.SUCCESS


@pytest.mark.asyncio
async def test_argument_canonicalization_failure_records_arg_error() -> None:
    """Non-finite arguments are malformed MCP client input, not success.

    ``canonical_json(arguments)`` rejects ``inf`` before dispatch. The handler
    must still return the normal ARG_ERROR tool response and record the same
    structured error payload for audit replay.
    """
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        response = await _call_handler(
            server.request_handlers,
            "set_source",
            {
                "plugin": "csv",
                "on_success": "out",
                "options": {"non_finite": float("inf")},
                "on_validation_failure": "quarantine",
            },
        )

    call_result = response.root
    assert call_result.isError is True
    body = {
        "success": False,
        "error_code": "argument_canonicalization_failed",
        "error": "Tool 'set_source' arguments are not canonical JSON (ValueError).",
    }
    assert call_result.content[0].text == json.dumps(body)

    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.ARG_ERROR
    assert inv.tool_name == "set_source"
    assert inv.error_class == "ValueError"
    assert inv.error_category is ToolArgumentErrorCategory.CANONICALIZATION
    assert inv.error_message == "ValueError"
    assert inv.version_after is None
    assert hashlib.sha256(inv.arguments_canonical.encode("utf-8")).hexdigest() == inv.arguments_hash
    assert inv.result_canonical == canonical_json(body) and inv.result_hash == stable_hash(body)


@pytest.mark.asyncio
async def test_result_canonicalization_failure_is_plugin_crash_never_sentinel() -> None:
    """Un-canonicalizable SUCCESS output crashes; no synthesized evidence.

    ``result_dict`` is our own handler's output, so a non-finite float in it
    is a bug in our code (contrast the *arguments* path, which is Tier-3 LLM
    input and takes the bounded sentinel). The finally block must reclassify
    to PLUGIN_CRASH, record ``result_canonical is None`` — never a sentinel
    hash masquerading as the real result — and re-raise so the client does
    not receive an unaudited success.
    """
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        probe = _ProbeRecorder()
        server = create_server(catalog, Path(td), recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        with patch(
            "elspeth.composer_mcp.server._dispatch_tool",
            return_value={"success": True, "data": {"non_finite": float("inf")}},
        ):
            response = await _call_handler(server.request_handlers, "get_pipeline_state", {})

    # The MCP SDK frames the re-raised canonicalization failure as an
    # isError CallToolResult AFTER the inner finally recorded the audit row.
    assert response.root.isError is True

    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.PLUGIN_CRASH
    assert inv.error_class == "ValueError"
    # Class-name-only echo — pins the redaction discipline for this path.
    assert inv.error_message == "ValueError"
    assert inv.result_canonical is None
    assert inv.result_hash is None
    assert inv.version_after is None


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("set_output", {"sink_name": "main", "options": {}, "on_write_failure": "discard"}),
        ("set_output", {"sink_name": "main", "plugin": "csv", "on_write_failure": "discard"}),
        ("set_pipeline", {"source": None, "nodes": [], "edges": []}),
        ("patch_output_options", {"patch": {"mode": "append"}}),
    ],
)
@pytest.mark.asyncio
async def test_malformed_mutation_args_before_collision_check_record_arg_error(
    tool_name: str,
    arguments: dict,
) -> None:
    """Malformed mutation args must not be audited as plugin crashes."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        response = await _call_handler(server.request_handlers, tool_name, arguments)

    assert len(probe.invocations) == 1
    _assert_tool_argument_error_response_and_audit(response, probe, tool_name=tool_name)


@pytest.mark.asyncio
async def test_patch_output_options_missing_patch_records_arg_error_after_existing_output() -> None:
    """Missing patch on an existing output is malformed input, not a plugin crash."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        data_root = scratch / "data"
        data_root.mkdir()
        probe = _ProbeRecorder()
        # A local sink path needs a configured data root, or the seed is refused and no output exists.
        server = create_server(
            catalog,
            scratch,
            recorder=probe,
            runtime_preflight=None,
            runtime_preflight_settings_hash=None,
            mcp_root_authority=McpConfiguredRootAuthority(data_root),
        )
        seeded = await _call_handler(server.request_handlers, "set_output", _valid_csv_output_args())
        response = await _call_handler(server.request_handlers, "patch_output_options", {"sink_name": "main"})

    assert seeded.root.isError is not True
    assert len(probe.invocations) == 2
    assert probe.invocations[0].status == ComposerToolStatus.SUCCESS
    _assert_tool_argument_error_response_and_audit(response, probe, tool_name="patch_output_options", invocation_index=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", [False, True], ids=["ordinary", "credential"])
async def test_flat_mcp_refuses_malformed_plugin_with_value_free_audit_and_no_state_change(tmp_path: Path, credential: bool) -> None:
    synthetic = "sk-" + "a" * 20 + "T3Bl" + "bkFJ" + "A" * 20
    options = {"api_key": synthetic} if credential else {"note": "ordinary"}
    malformed = {
        "source": {"plugin": [], "on_success": "main", "on_validation_failure": "discard", "options": options},
        "nodes": [],
        "edges": [],
        "outputs": [],
    }
    probe = _ProbeRecorder()
    server = create_server(create_catalog_service(), tmp_path, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
    response = await _call_handler(server.request_handlers, "set_pipeline", malformed)
    (invocation,) = probe.invocations
    if credential:
        assert response.root.isError is True
        assert invocation.status is ComposerToolStatus.ARG_ERROR and invocation.version_after is None
        assert invocation.error_category is ToolArgumentErrorCategory.CREDENTIAL_MATERIAL
        assert invocation.result_canonical is None and invocation.result_hash is None
    else:
        _assert_tool_argument_error_response_and_audit(response, probe, tool_name="set_pipeline")
        assert invocation.error_category is ToolArgumentErrorCategory.SCHEMA_SHAPE
    assert invocation.arguments_canonical is not None
    assert json.loads(invocation.arguments_canonical) == {
        "_redaction_status": "invalid_tool_arguments",
        "error_class": "<redacted-arg-error-class>" if credential else "ToolArgumentError",
        "field_count": len(malformed),
    }
    assert synthetic not in response.root.content[0].text
    if credential:
        assert 'text starting with "sk-" (API key)' in response.root.content[0].text
    else:
        assert "api_key" not in response.root.content[0].text
    assert synthetic not in repr(invocation)

    inspection = await _call_handler(server.request_handlers, "get_pipeline_state", {})
    assert not inspection.root.isError
    state = json.loads(inspection.root.content[0].text)["state"]
    assert state == _empty_state_dict()
    assert state["version"] == invocation.version_before


@pytest.mark.asyncio
async def test_set_pipeline_output_without_options_preserves_candidate_refusal() -> None:
    """Absent output options reach the candidate and remain a completed refusal."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        response = await _call_handler(
            server.request_handlers,
            "set_pipeline",
            {
                "source": {"plugin": "null", "on_success": "rows", "on_validation_failure": "discard"},
                "nodes": [],
                "edges": [],
                "outputs": [
                    {
                        "sink_name": "main",
                        "plugin": "csv",
                        "on_write_failure": "discard",
                    },
                ],
            },
        )

    call_result = response.root
    assert call_result.isError is True
    payload = json.loads(call_result.content[0].text)
    assert payload["success"] is False
    entry = payload["validation"]["errors"][0]
    assert (entry["error_code"], entry["rejected_component"]) == ("plugin_options_invalid", "output:main")
    assert "Missing options." in entry["message"]
    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.FAILED
    assert inv.result_canonical is not None
    recorded_payload = json.loads(inv.result_canonical)
    assert recorded_payload["success"] is False
    assert recorded_payload == payload


@pytest.mark.asyncio
async def test_audit_records_in_order_across_session() -> None:
    """A multi-call session must record invocations in dispatch order."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        await _call_handler(server.request_handlers, "new_session", {"name": "T"})
        await _call_handler(server.request_handlers, "list_sessions", {})
        await _call_handler(server.request_handlers, "load_session", {"session_id": "NOT_HEX"})
    assert [i.tool_name for i in probe.invocations] == [
        "new_session",
        "list_sessions",
        "load_session",
    ]
    assert [i.status for i in probe.invocations] == [
        ComposerToolStatus.SUCCESS,
        ComposerToolStatus.SUCCESS,
        ComposerToolStatus.ARG_ERROR,
    ]


@pytest.mark.asyncio
async def test_plugin_crash_path_records_before_reraise() -> None:
    """W3 fix: PLUGIN_CRASH must record before the exception propagates.

    The MCP ``call_tool`` handler wraps ``_dispatch_tool`` in a
    ``try/except Exception`` that captures ``status = PLUGIN_CRASH``,
    ``error_class = type(exc).__name__``, ``error_message =
    type(exc).__name__`` (class-name only — pins the redaction
    discipline against future drift that would echo ``str(exc)``)
    and re-raises. The outer ``finally`` then writes the invocation
    record before the exception leaves the coroutine.

    Note on the propagation seam: the MCP SDK's ``call_tool`` request
    handler wraps tool exceptions into a ``CallToolResult(isError=True)``
    response at the protocol-transport layer. So the user-visible
    behaviour is ``isError=True`` content rather than a propagating
    Python exception — but the audit invariant is independent of the
    transport's framing. The ``finally`` block inside the inner
    ``call_tool`` decorator runs on the exception path BEFORE the
    transport layer converts it. This test asserts the audit row
    landed regardless of how the MCP transport surfaced the failure.

    This test was missing from the initial slice — the module
    docstring claimed all three paths were covered but only SUCCESS
    and ARG_ERROR had tests. Closes Python-engineer review W3.
    """
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        # Patch the dispatcher seam to raise a plain RuntimeError —
        # the canonical "plugin bug" shape per
        # docs/guides/data-trust-and-error-handling.md §Plugin
        # Ownership. Anything other than ToolArgumentError /
        # (ValueError, KeyError, TypeError) flows through the
        # PLUGIN_CRASH except branch.
        with patch(
            "elspeth.composer_mcp.server._dispatch_tool",
            side_effect=RuntimeError("synthetic plugin bug"),
        ):
            response = await _call_handler(
                server.request_handlers,
                "new_session",
                {"name": "CrashTest"},
            )

    # Transport-layer framing: the MCP SDK converts the propagating
    # RuntimePLUGIN_CRASH into an ``isError=True`` CallToolResult
    # AFTER the inner handler's ``finally`` ran. The audit row was
    # already written.
    call_result = response.root
    assert call_result.isError is True

    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.PLUGIN_CRASH
    assert inv.tool_name == "new_session"
    assert inv.error_class == "RuntimeError"
    # Class-name-only echo — pins the redaction discipline. A future
    # regression that switched to ``str(exc)`` would echo the
    # operator-readable "synthetic plugin bug" message into the
    # audit trail; this assertion catches that.
    assert inv.error_message == "RuntimeError"
    # PLUGIN_CRASH ⇒ version_after is None (the dispatch did not
    # complete; the SUCCESS reset path inside the finally only fires
    # for status == SUCCESS).
    assert inv.version_after is None
    # No result_canonical or result_hash on the crash path — the LLM
    # never saw a tool result, so the audit row faithfully records
    # "no result was produced".
    assert inv.result_canonical is None
    assert inv.result_hash is None


@pytest.mark.asyncio
async def test_bare_dispatch_value_error_is_plugin_crash_not_arg_error() -> None:
    """Internal ValueError escaping dispatch is a plugin bug, not bad LLM args."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
        with patch(
            "elspeth.composer_mcp.server._dispatch_tool",
            side_effect=ValueError("synthetic internal bug"),
        ):
            response = await _call_handler(
                server.request_handlers,
                "new_session",
                {"name": "CrashTest"},
            )

    call_result = response.root
    assert call_result.isError is True

    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.PLUGIN_CRASH
    assert inv.tool_name == "new_session"
    assert inv.error_class == "ValueError"
    assert inv.error_message == "ValueError"
    assert inv.version_after is None
    assert inv.result_canonical is None
    assert inv.result_hash is None


@pytest.mark.asyncio
async def test_response_json_serialization_failure_is_plugin_crash_not_success() -> None:
    """Failure while producing the MCP-visible response must not audit SUCCESS."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(catalog, scratch, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)

        bad_result = {
            "success": True,
            "data": object(),
            "state": _empty_state_dict(),
        }
        with patch(
            "elspeth.composer_mcp.server._dispatch_tool",
            return_value=bad_result,
        ):
            response = await _call_handler(
                server.request_handlers,
                "list_sessions",
                {},
            )

    call_result = response.root
    assert call_result.isError is True

    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.PLUGIN_CRASH
    assert inv.tool_name == "list_sessions"
    assert inv.error_class == "TypeError"
    assert inv.error_message == "TypeError"
    assert inv.version_after is None
    assert inv.result_canonical is None
    assert inv.result_hash is None


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["new_on_failure", "load", "mutate", "delete", "unsaved"])
async def test_preview_audit_follows_initial_checkout_across_preflight(tmp_path: Path, transition: str) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def preflight(state: CompositionState) -> ValidationResult:
        started.set()
        await release.wait()
        if transition == "new_on_failure":
            raise RuntimeError("private preflight diagnostic")
        return ValidationResult(
            is_valid=True,
            checks=[],
            errors=[],
            readiness=ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[]),
        )

    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=preflight, runtime_preflight_settings_hash="settings")
    handlers = server.request_handlers
    manager = SessionManager(tmp_path)
    first, second = "aaaaaaaaaaaa", "bbbbbbbbbbbb"
    manager.save(first, CompositionState.from_dict({**_empty_state_dict(), "version": 17}))
    manager.save(second, CompositionState.from_dict({**_empty_state_dict(), "version": 23}))

    async def load(session_id: str) -> None:
        loaded = await _call_handler(handlers, "load_session", {"session_id": session_id})
        assert not loaded.root.isError

    if transition != "unsaved":
        await load(first)
    preview = asyncio.create_task(_call_handler(handlers, "preview_pipeline", {}))
    try:
        await asyncio.wait_for(started.wait(), timeout=60)
        if transition == "new_on_failure":
            created = await _call_handler(handlers, "new_session", {"name": "other"})
            assert not created.root.isError
            second = json.loads(created.root.content[0].text)["data"]["session_id"]
        elif transition == "mutate":
            changed = await _call_handler(handlers, "set_metadata", {"patch": {"name": "changed"}})
            assert json.loads(changed.root.content[0].text)["state"]["version"] != 17
        elif transition == "delete":
            deleted = await _call_handler(handlers, "delete_session", {"session_id": first})
            assert not deleted.root.isError
            await _call_handler(handlers, "list_sessions", {})
        else:
            if transition == "unsaved":
                # Neither checkout owns a preview started without a session.
                await load(first)
            await load(second)
    finally:
        release.set()
        response = await preview

    if transition == "delete":
        await load(second)
    if transition != "mutate":
        other = events_sidecar_path(tmp_path, second)
        other_tools = [json.loads(line)["tool_name"] for line in other.read_text(encoding="utf-8").splitlines()]
        assert "preview_pipeline" not in other_tools
        if transition == "delete":
            assert other_tools == ["load_session"]
            assert json.loads((tmp_path / "sessionless.events.jsonl").read_text())["tool_name"] == "list_sessions"
        verify_events_sidecar_integrity(other)
    sidecar = events_sidecar_path(tmp_path, first)
    if transition == "unsaved":
        assert json.loads(sidecar.read_text())["tool_name"] == "load_session"
        sidecar = tmp_path / "sessionless.events.jsonl"
    evidence = sidecar.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in evidence.splitlines()]
    (row,) = [item for item in rows if item["tool_name"] == "preview_pipeline"]
    assert row["version_before"] == (1 if transition == "unsaved" else 17)
    if transition == "new_on_failure":
        assert response.root.isError and response.root.content[0].text == "Tool error: RuntimeError"
        assert "private preflight diagnostic" not in evidence
        assert row["status"] == "plugin_crash" and row["version_after"] is None
        assert row["error_message"] == "RuntimeError"
    else:
        assert not response.root.isError
        assert row["status"] == "success"
        assert row["version_after"] == row["version_before"] == json.loads(response.root.content[0].text)["state"]["version"]
        _assert_completed_sidecar_result(row, response.root)
    verify_events_sidecar_integrity(sidecar)


@pytest.mark.asyncio
async def test_preview_runtime_preflight_failure_records_before_transport_error() -> None:
    """preview_pipeline runtime preflight failure must land an audit row.

    Runtime preflight runs before the normal preview tool handler. A
    failure there is still caused by this tool call, so the standalone
    MCP audit sidecar must record PLUGIN_CRASH before the MCP transport
    frames the exception as an error result.
    """
    catalog = create_catalog_service()

    async def failing_preflight(_state) -> object:
        raise RuntimeError("synthetic runtime preflight bug")

    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(
            catalog,
            scratch,
            recorder=probe,
            runtime_preflight=failing_preflight,
            runtime_preflight_settings_hash="settings-hash",
        )
        response = await _call_handler(
            server.request_handlers,
            "preview_pipeline",
            {},
        )

    call_result = response.root
    assert call_result.isError is True
    assert call_result.content[0].text == "Tool error: RuntimeError"
    assert "synthetic runtime preflight bug" not in call_result.content[0].text
    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.PLUGIN_CRASH
    assert inv.tool_name == "preview_pipeline"
    assert inv.error_class == "RuntimeError"
    assert inv.error_message == "RuntimeError"
    assert inv.version_after is None
    assert inv.result_canonical is None
    assert inv.result_hash is None


@pytest.mark.asyncio
async def test_preview_runtime_preflight_validation_error_is_plugin_crash_not_arg_error() -> None:
    """Pydantic preflight failures are runtime failures, not LLM argument errors."""
    catalog = create_catalog_service()

    async def failing_preflight(_state) -> object:
        raise _preflight_validation_error()

    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(
            catalog,
            scratch,
            recorder=probe,
            runtime_preflight=failing_preflight,
            runtime_preflight_settings_hash="settings-hash",
        )
        response = await _call_handler(
            server.request_handlers,
            "preview_pipeline",
            {},
        )

    call_result = response.root
    assert call_result.isError is True
    assert call_result.content[0].text == "Tool error: ValidationError"
    assert "input_value" not in call_result.content[0].text
    assert "enabled" not in call_result.content[0].text
    assert "yes" not in call_result.content[0].text
    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.PLUGIN_CRASH
    assert inv.tool_name == "preview_pipeline"
    assert inv.error_class == "ValidationError"
    assert inv.error_message == "ValidationError"
    assert inv.version_after is None
    assert inv.result_canonical is None
    assert inv.result_hash is None


@pytest.mark.asyncio
async def test_preview_runtime_preflight_missing_settings_hash_is_plugin_crash_not_arg_error() -> None:
    """Runtime preflight configuration errors must not be returned as ARG_ERROR."""
    catalog = create_catalog_service()

    async def passing_preflight(_state) -> object:
        raise AssertionError("preflight must not run without a settings hash")

    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        probe = _ProbeRecorder()
        server = create_server(
            catalog,
            scratch,
            recorder=probe,
            runtime_preflight=passing_preflight,
            runtime_preflight_settings_hash=None,
        )
        response = await _call_handler(
            server.request_handlers,
            "preview_pipeline",
            {},
        )

    call_result = response.root
    assert call_result.isError is True
    assert call_result.content[0].text == "Tool error: ValueError"
    assert "runtime_preflight_settings_hash" not in call_result.content[0].text
    assert len(probe.invocations) == 1
    inv = probe.invocations[0]
    assert inv.status == ComposerToolStatus.PLUGIN_CRASH
    assert inv.tool_name == "preview_pipeline"
    assert inv.error_class == "ValueError"
    assert inv.error_message == "ValueError"
    assert inv.version_after is None
    assert inv.result_canonical is None
    assert inv.result_hash is None


def _assert_completed_sidecar_result(row: dict[str, object], reply: CallToolResult) -> None:
    (content,) = reply.content
    assert isinstance(content, TextContent)
    assert reply.model_dump(by_alias=True, exclude_none=True) == {
        "content": [{"type": "text", "text": content.text}],
        "isError": reply.isError,
    }
    payload = json.loads(content.text)
    assert "result_variant" not in payload and "display_result_variant" not in payload
    assert row["result_canonical"] == canonical_json(payload)
    assert row["result_hash"] == stable_hash(payload)
    assert row["result_variant"] == row["display_result_variant"] == "completed"


@pytest.mark.asyncio
async def test_sidecar_retains_only_the_offered_schema_hints(tmp_path: Path) -> None:
    catalog = create_catalog_service()
    server = create_server(catalog, tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    inventory = await _call_handler(server.request_handlers, "list_sources", {})
    created = await _call_handler(server.request_handlers, "new_session", {"name": "schema"})
    schema = await _call_handler(server.request_handlers, "get_plugin_schema", {"plugin_type": "source", "name": "csv"})
    assert not inventory.root.isError and not created.root.isError and not schema.root.isError

    offered = frozenset(definition["name"] for definition in _build_tool_defs())
    hints = catalog.get_schema("source", "csv").composer_hints
    expected = [hint.text for hint in hints if hint.requires_tools <= offered]
    assert 0 < len(expected) < len(hints)
    assert json.loads(schema.root.content[0].text)["data"]["composer_hints"] == expected

    sidecar = events_sidecar_path(tmp_path, json.loads(created.root.content[0].text)["data"]["session_id"])
    unsaved = tmp_path / "sessionless.events.jsonl"
    verify_events_sidecar_integrity(unsaved)
    rows = [json.loads(unsaved.read_text()), *(json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines())]
    assert [row["tool_name"] for row in rows] == ["list_sources", "new_session", "get_plugin_schema"]
    for row, reply in zip(rows, (inventory, created, schema), strict=True):
        assert row["status"] == "success"
        _assert_completed_sidecar_result(row, reply.root)
    verify_events_sidecar_integrity(sidecar)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("inspect_prompt_targets", {"node_id": "missing"}),
        ("not_registered", {}),
        ("set_output", {**_valid_csv_output_args(), "options": {}}),
    ],
)
async def test_sidecar_retains_completed_refusal(tmp_path: Path, tool: str, arguments: dict[str, object]) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    await _call_handler(server.request_handlers, "new_session", {"name": "refusal"})
    refused = await _call_handler(server.request_handlers, tool, arguments)
    assert refused.root.isError is True
    payload = json.loads(refused.root.content[0].text)
    assert payload["success"] is False
    if tool == "set_output":
        assert payload["validation"]["errors"][0]["error_code"] == "plugin_options_invalid"
    (sidecar,) = tmp_path.glob("*.events.jsonl")
    _, row = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()]
    assert row["tool_name"] == tool
    assert row["status"] == "failed"
    assert row["version_before"] == row["version_after"]
    _assert_completed_sidecar_result(row, refused.root)
    verify_events_sidecar_integrity(sidecar)


@pytest.mark.asyncio
async def test_sidecar_drops_result_variant_after_canonicalization_failure(tmp_path: Path) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    await _call_handler(server.request_handlers, "new_session", {"name": "canonicalization"})

    def fail_on_result(value: object) -> str:
        if isinstance(value, dict) and "success" in value and value["success"] is True:
            raise ValueError("synthetic result canonicalization failure")
        return canonical_json(value)

    with patch("elspeth.composer_mcp.server.canonical_json", new=fail_on_result):
        response = await _call_handler(server.request_handlers, "list_sources", {})
    assert response.root.isError is True
    (sidecar,) = tmp_path.glob("*.events.jsonl")
    _, row = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()]
    assert row["tool_name"] == "list_sources"
    assert row["status"] == "plugin_crash"
    assert row["error_class"] == "ValueError"
    assert row["result_canonical"] is None
    assert row["result_hash"] is None
    assert row["version_after"] is None
    assert "result_variant" not in row
    assert row["display_result_variant"] == "substitution"
    verify_events_sidecar_integrity(sidecar)


@pytest.mark.asyncio
async def test_failed_sidecar_prevents_subsequent_session_mutations(tmp_path: Path) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    handlers = server.request_handlers
    manager = SessionManager(tmp_path)
    session_id = "aaaaaaaaaaaa"
    state = CompositionState.from_dict({**_empty_state_dict(), "version": 17})
    manager.save(session_id, state)
    loaded = await _call_handler(handlers, "load_session", {"session_id": session_id})
    assert not loaded.root.isError
    with patch("elspeth.composer_mcp.audit.os.fsync", side_effect=OSError("uncertain write")):
        failed = await _call_handler(handlers, "list_sessions", {})
    assert failed.root.isError
    sidecar = events_sidecar_path(tmp_path, session_id)
    after_failure = sidecar.read_bytes()

    refused = await _call_handler(handlers, "delete_session", {"session_id": session_id})
    assert refused.root.isError
    assert manager.load(session_id) == state
    assert sidecar.read_bytes() == after_failure


@pytest.mark.asyncio
@pytest.mark.parametrize("active", ["same", "other", "none"])
async def test_delete_session_persists_deletion_audit_record(active: str) -> None:
    """Successful delete_session must leave a durable audit tombstone."""
    catalog = create_catalog_service()
    with tempfile.TemporaryDirectory() as td:
        scratch = Path(td)
        # Drive the production recorder through the server and verify the resulting files.
        server = create_server(catalog, scratch, runtime_preflight=None, runtime_preflight_settings_hash=None)  # default JsonlEventRecorder
        # Create + save + delete.
        r = await _call_handler(server.request_handlers, "new_session", {"name": "X"})
        import json as _json

        sid = _json.loads(r.root.content[0].text)["data"]["session_id"]
        sidecar = events_sidecar_path(scratch, sid)
        await _call_handler(server.request_handlers, "save_session", {"session_id": sid})
        assert sidecar.exists()
        if active == "none":
            server = create_server(catalog, scratch, runtime_preflight=None, runtime_preflight_settings_hash=None)
        if active == "other":
            opened = await _call_handler(server.request_handlers, "new_session", {})
            other = events_sidecar_path(scratch, json.loads(opened.root.content[0].text)["data"]["session_id"])
            before = other.read_bytes()
        deleted = await _call_handler(server.request_handlers, "delete_session", {"session_id": sid})
        assert not deleted.root.isError
        if active == "other":
            assert other.read_bytes() == before
        assert not (scratch / f"{sid}.json").exists()
        assert sidecar.exists()
        lines = sidecar.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 3
        records = [_json.loads(line) for line in lines]
        assert [record["tool_name"] for record in records] == [
            "new_session",
            "save_session",
            "delete_session",
        ]
        assert all(record["status"] == ComposerToolStatus.SUCCESS.value for record in records)
        deletion_record = records[-1]
        assert "state" not in json.loads(deleted.root.content[0].text)
        assert deletion_record["tool_name"] == "delete_session"
        assert deletion_record["status"] == ComposerToolStatus.SUCCESS.value
        _assert_completed_sidecar_result(deletion_record, deleted.root)
        verify_events_sidecar_integrity(sidecar)

        listed = await _call_handler(server.request_handlers, "list_sessions", {})
        assert sidecar.read_text(encoding="utf-8").splitlines() == lines
        listing = json.loads((scratch / "sessionless.events.jsonl").read_text())
        assert listing["tool_name"] == "list_sessions"
        assert "state" not in json.loads(listed.root.content[0].text)
        _assert_completed_sidecar_result(listing, listed.root)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["delete_session", "load_session"])
async def test_missing_session_owns_its_failed_call(tmp_path: Path, name: str) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    opened = await _call_handler(server.request_handlers, "new_session", {})
    active = events_sidecar_path(tmp_path, json.loads(opened.root.content[0].text)["data"]["session_id"])
    before = active.read_bytes()
    reply = await _call_handler(server.request_handlers, name, {"session_id": "aaaaaaaaaaaa"})
    assert reply.root.isError and active.read_bytes() == before
    assert "state" not in json.loads(reply.root.content[0].text)
    path = tmp_path / "aaaaaaaaaaaa.events.jsonl"
    row = json.loads(path.read_text())
    assert (row["tool_name"], row["status"]) == (name, "failed")
    _assert_completed_sidecar_result(row, reply.root)
    verify_events_sidecar_integrity(path)


@pytest.mark.asyncio
async def test_recovered_deletion_leaves_the_other_checkout_writable(tmp_path: Path) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    opened = await _call_handler(server.request_handlers, "new_session", {})
    active = json.loads(opened.root.content[0].text)["data"]["session_id"]
    sid = "aaaaaaaaaaaa"
    SessionManager(tmp_path).save(sid, CompositionState.from_dict(_empty_state_dict()))
    (tmp_path / f"{sid}.events.jsonl").mkdir()
    deleted = await _call_handler(server.request_handlers, "delete_session", {"session_id": sid})
    assert not deleted.root.isError
    recovered = tmp_path / f"{sid}.events.recovered.jsonl"
    verify_events_sidecar_integrity(recovered)
    _assert_completed_sidecar_result(json.loads(recovered.read_text()), deleted.root)
    saved = await _call_handler(server.request_handlers, "save_session", {"session_id": active})
    assert not saved.root.isError
    lines = events_sidecar_path(tmp_path, active).read_bytes().splitlines()
    assert [json.loads(line)["tool_name"] for line in lines] == ["new_session", "save_session"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["delete_session", "list_sessions"])
async def test_no_success_when_both_event_files_refuse_the_call(tmp_path: Path, name: str) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    sid = "aaaaaaaaaaaa"
    SessionManager(tmp_path).save(sid, CompositionState.from_dict(_empty_state_dict()))
    target = sid if name == "delete_session" else "sessionless"
    (tmp_path / f"{target}.events.jsonl").mkdir()
    (tmp_path / f"{target}.events.recovered.jsonl").mkdir()
    result = await _call_handler(server.request_handlers, name, {"session_id": sid} if name == "delete_session" else {})
    assert result.root.isError and "Audit integrity failure" in result.root.content[0].text
    if name == "delete_session":
        assert not (tmp_path / f"{sid}.json").exists()
        assert "Session deleted" in result.root.content[0].text
        assert "record" in result.root.content[0].text


@pytest.mark.asyncio
async def test_late_delete_record_failure_leaves_one_copy(tmp_path: Path) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    sid = "aaaaaaaaaaaa"
    SessionManager(tmp_path).save(sid, CompositionState.from_dict(_empty_state_dict()))
    with patch("elspeth.composer_mcp.audit.os.fsync", side_effect=[OSError("uncertain write"), None]):
        result = await _call_handler(server.request_handlers, "delete_session", {"session_id": sid})
    assert not (tmp_path / f"{sid}.json").exists()
    assert not (tmp_path / f"{sid}.events.recovered.jsonl").exists()
    assert json.loads(events_sidecar_path(tmp_path, sid).read_text())["tool_name"] == "delete_session"
    assert result.root.isError and "Session deleted" in result.root.content[0].text


@pytest.mark.asyncio
async def test_sessionless_records_are_durable_before_the_next_call(tmp_path: Path) -> None:
    from elspeth.composer_mcp import server as server_module

    catalog = create_catalog_service()
    server = create_server(catalog, tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    await _call_handler(server.request_handlers, "list_sessions", {})
    unsaved = tmp_path / "sessionless.events.jsonl"
    before = unsaved.read_bytes()
    assert json.loads(before)["tool_name"] == "list_sessions"

    on_disk_while_responding: list[list[str]] = []
    redact = server_module.redact_source_storage_path

    def observe_then_redact(state):
        on_disk_while_responding.append(
            [line for sidecar in sorted(tmp_path.glob("*.events.jsonl")) for line in sidecar.read_text(encoding="utf-8").splitlines()]
        )
        return redact(state)

    with patch.object(server_module, "redact_source_storage_path", side_effect=observe_then_redact):
        response = await _call_handler(server.request_handlers, "new_session", {"name": "X"})

    assert on_disk_while_responding, "new_session response was never redacted"
    assert [json.loads(line)["tool_name"] for line in on_disk_while_responding[-1]] == ["list_sessions"]
    session_id = json.loads(response.root.content[0].text)["data"]["session_id"]
    lines = events_sidecar_path(tmp_path, session_id).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["tool_name"] for line in lines] == ["new_session"]
    assert unsaved.read_bytes() == before


@pytest.mark.asyncio
async def test_diff_pipeline_uses_saved_baseline_from_sdk_on_each_read(tmp_path: Path) -> None:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    web_catalog = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    probe = _ProbeRecorder()
    server = create_server(catalog, tmp_path, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
    manager = SessionManager(tmp_path)
    saved_id, _ = manager.new_session()
    state, _ = state_cases()["full"]
    path = manager.save(saved_id, state)
    saved_bytes, saved_checkout = path.read_bytes(), manager.checkout(saved_id)
    baseline = saved_checkout.state

    loaded = await _call_handler(server.request_handlers, "load_session", {"session_id": saved_id})
    assert not loaded.root.isError and json.loads(loaded.root.content[0].text)["success"]

    for source_cleared in (False, True):
        if source_cleared:
            cleared = await _call_handler(server.request_handlers, "clear_source", {})
            assert not cleared.root.isError and json.loads(cleared.root.content[0].text)["success"]
        mcp = await _call_handler(server.request_handlers, "diff_pipeline", {})
        assert not mcp.root.isError
        response = json.loads(mcp.root.content[0].text)
        current = CompositionState.from_dict(response["state"])
        web = execute_tool(
            "diff_pipeline",
            {},
            current,
            web_catalog,
            baseline=baseline,
            plugin_snapshot=snapshot,
            validate_arguments=True,
        )
        web_response = json.loads(serialize_admitted_discovery_result(admit_discovery_result("diff_pipeline", web)))
        assert response["success"] and web_response["success"]
        assert response["version"] == web_response["version"] == baseline.version + int(source_cleared)
        assert json.dumps(response["data"]) == json.dumps(web_response["data"])
        assert response["data"]["from_version"] == baseline.version
        assert response["data"]["sources_changed"] is source_cleared
        assert "baseline_kind" not in response["data"]
        if source_cleared:
            assert list(response["data"]["sources"]) == ["added", "removed", "modified"]
            assert response["data"]["sources"] == {"added": [], "removed": ["source"], "modified": []}
            assert response["data"]["total_changes"] == 1
        else:
            assert "sources" not in response["data"] and response["data"]["total_changes"] == 0
        invocation = probe.invocations[-1]
        assert invocation.status is ComposerToolStatus.SUCCESS and invocation.tool_name == "diff_pipeline"
        assert invocation.version_before == invocation.version_after == current.version
        canonical = json.dumps(response, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert invocation.result_canonical == canonical
        assert invocation.result_hash == hashlib.sha256(canonical.encode()).hexdigest()

    assert path.read_bytes() == saved_bytes and manager.checkout(saved_id) == saved_checkout


@pytest.mark.asyncio
async def test_audit_information_selected_data_matches_web_and_cache_readmission(tmp_path: Path) -> None:
    from elspeth.web.composer.discovery_cache import admitted_result_from_cached_discovery_payload, cached_discovery_payload
    from elspeth.web.composer.tools._registry import _CACHEABLE_DISCOVERY_TOOL_NAMES

    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    web_catalog = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    probe = _ProbeRecorder()
    server = create_server(catalog, tmp_path, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
    state = CompositionState.from_dict(_empty_state_dict())

    tool_name = "get_audit_info"
    mcp = await _call_handler(server.request_handlers, tool_name, {})
    assert not mcp.root.isError
    mcp_response = json.loads(mcp.root.content[0].text)
    web = execute_tool(tool_name, {}, state, web_catalog, plugin_snapshot=snapshot, validate_arguments=True)
    admitted = admit_discovery_result(tool_name, web)
    web_response = json.loads(serialize_admitted_discovery_result(admitted))
    assert mcp_response["success"] and web_response["success"]
    data = web_response["data"]
    assert json.dumps(mcp_response["data"]) == json.dumps(data)
    assert list(data) == ["enabled", "composer_modifiable", "summary", "audit_export_summary"]
    assert data["enabled"] is True and data["composer_modifiable"] is False
    assert probe.invocations[-1].status == ComposerToolStatus.SUCCESS

    assert tool_name in _CACHEABLE_DISCOVERY_TOOL_NAMES
    latest = state.with_metadata({"description": "A later revision"})
    cached = admitted_result_from_cached_discovery_payload(tool_name, latest, cached_discovery_payload(admitted))
    cached_response = json.loads(serialize_admitted_discovery_result(cached))
    assert json.dumps(cached_response["data"]) == json.dumps(data)
    assert cached_response["version"] == latest.version != web_response["version"]

    arguments = {"enabled": False}
    refused = await _call_handler(server.request_handlers, tool_name, arguments)
    _assert_tool_argument_error_response_and_audit(refused, probe, tool_name=tool_name, invocation_index=1)
    with pytest.raises(ToolArgumentError):
        execute_tool(
            tool_name,
            arguments,
            state,
            web_catalog,
            plugin_snapshot=snapshot,
            validate_arguments=True,
            raise_schema_argument_errors=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_text", "code"),
    [
        ("union_field_collision", None),
        ("unknown_node_type", "unknown_node_type"),
        ("coalesce_policy_invalid; unknown node_type. Expected a declared node kind.", "unknown_node_type"),
        ("  Coalesce on_success must point to a sink  ", None),
        ("LOG UNKNOWN_NODE_TYPE END. Expected a declared node kind.", "unknown_node_type"),
        ("  An uncatalogued message with no matching pattern.  ", None),
    ],
    ids=["runtime-reason", "exact-code", "first-regex", "ambiguous-regex", "fuzzy-code", "fallback"],
)
async def test_explanation_preserves_echo_code_presence_and_order_across_surfaces(
    tmp_path: Path, error_text: str, code: str | None
) -> None:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    web_catalog = PolicyCatalogView.for_trained_operator(catalog, snapshot)
    probe = _ProbeRecorder()
    server = create_server(catalog, tmp_path, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
    state = CompositionState.from_dict(_empty_state_dict())
    name = "explain_validation_error"
    arguments = {"error_text": error_text}

    mcp = await _call_handler(server.request_handlers, name, arguments)
    assert not mcp.root.isError
    mcp_response = json.loads(mcp.root.content[0].text)
    web = execute_tool(name, arguments, state, web_catalog, plugin_snapshot=snapshot, validate_arguments=True)
    web_response = json.loads(serialize_admitted_discovery_result(admit_discovery_result(name, web)))
    assert mcp_response["success"] and web_response["success"]

    data = web_response["data"]
    assert json.dumps(mcp_response["data"]) == json.dumps(data) == json.dumps(dict(web.data))
    assert data["error_text"] == error_text
    assert data.get("error_code") == code and ("error_code" in data) is (code is not None)
    keys = ["error_text", "error_code"] if code is not None else ["error_text"]
    assert list(data) == [*keys, "explanation", "suggested_fix"]
    assert probe.invocations[-1].status == ComposerToolStatus.SUCCESS
    assert mcp_response["version"] == web_response["version"] == state.version


@pytest.mark.asyncio
@pytest.mark.parametrize("supplied", [False, True], ids=["omitted", "explicit-empty"])
async def test_set_pipeline_output_option_presence_preserves_strict_web_and_flat_mcp_contracts(tmp_path: Path, supplied: bool) -> None:
    from elspeth.contracts.composer_llm_audit import ToolContractDialect
    from elspeth.web.composer.provider_gateway import _admit_composer_llm_completion
    from elspeth.web.composer.tools.wire_projection import encode_semantic_arguments
    from tests.helpers.session_fences import fenced_operation_context
    from tests.unit.web.composer import _helpers as composer_helpers
    from tests.unit.web.composer.test_compose_loop_persistence import _text_response, _tool_batch_response

    catalog = create_catalog_service()
    tool_name = "set_pipeline"
    output = {"sink_name": "main", "plugin": "json", "on_write_failure": "discard"}
    if supplied:
        output["options"] = {}
    arguments = {
        "source": {"plugin": "null", "on_success": "main", "on_validation_failure": "discard"},
        "nodes": [],
        "edges": [],
        "outputs": [output],
    }

    probe = _ProbeRecorder()
    server = create_server(catalog, tmp_path, recorder=probe, runtime_preflight=None, runtime_preflight_settings_hash=None)
    flat = await _call_handler(server.request_handlers, tool_name, arguments)
    assert flat.root.isError is True
    mcp_response = json.loads(flat.root.content[0].text)

    settings = composer_helpers._make_settings(
        data_dir=tmp_path,
        composer_strict_tools="forward_to_endpoint",
        composer_model="openai/gpt-4o",
    )
    service, session_id = composer_helpers._composer_service_with_session(catalog, settings)
    assert service._planner_dialect is ToolContractDialect.OPENAI_STRICT
    wire = encode_semantic_arguments(tool_name, ToolContractDialect.OPENAI_STRICT, arguments)
    replies = [_admit_composer_llm_completion(_tool_batch_response(("presence", tool_name, wire)))]

    async def completion(*args, **kwargs):
        if replies:
            return replies.pop()
        return _text_response("No pipeline change was applied. Supply a valid output configuration before retrying.")

    engine = service._session_engine
    assert engine is not None
    with (
        fenced_operation_context(
            engine, session_id, owner_instance_id=service._require_sessions_service().session_operation_owner_instance_id
        ) as operation,
        patch.object(service._provider_gateway, "_call_llm", new=completion),
        patch.object(type(service._advisor_checkpoint), "_run_advisor_checkpoint", composer_helpers._clean_advisor_checkpoint),
    ):
        web = await service._run_one_turn_for_test(
            session_id=session_id,
            initial_state=CompositionState.from_dict(_empty_state_dict()),
            session_operation_context=operation,
        )

    (web_outcome,) = web.tool_outcomes_for_assertion
    assert not web_outcome.response.success and mcp_response["success"] is False
    web_entry = web_outcome.response.validation.errors[0]
    assert mcp_response["validation"]["errors"][0] == web_entry.to_dict()
    assert web_entry.error_code == "plugin_options_invalid"
    assert ("Missing options." in web_entry.message) is not supplied
    assert web_outcome.pre_version == web_outcome.post_version == mcp_response["state"]["version"]

    web_invocation = next(invocation for invocation in web.tool_invocations if invocation.tool_name == tool_name)
    for invocation in (probe.invocations[0], web_invocation):
        assert invocation.status == ComposerToolStatus.FAILED
        assert invocation.arguments_canonical is not None
        saved_output = json.loads(invocation.arguments_canonical)["outputs"][0]
        assert ("options" in saved_output) is supplied
        if supplied:
            assert saved_output["options"] == {}
