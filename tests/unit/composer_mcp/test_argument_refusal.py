"""Compare MCP SDK argument feedback with the retained, value-free invocation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.types import CallToolResult, TextContent

from elspeth.composer_mcp.audit import verify_events_sidecar_integrity
from elspeth.composer_mcp.server import create_server
from elspeth.core.canonical import canonical_json, stable_hash
from elspeth.web.dependencies import create_catalog_service
from tests.unit.composer_mcp.test_call_tool_audit import _assert_completed_sidecar_result, _call_handler


async def _capture(tmp_path: Path, name: str, arguments: dict[str, object]) -> tuple[CallToolResult, dict[str, object]]:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    handlers = server.request_handlers
    created = await _call_handler(handlers, "new_session", {"name": "Orders"})
    assert created.root.isError is False
    before = json.loads(created.root.content[0].text)["state"]
    (session,) = tmp_path.glob("*.json")
    saved = session.read_bytes()
    result = await _call_handler(handlers, name, arguments)
    assert result.root.isError is True
    sidecar = session.with_suffix(".events.jsonl")
    verify_events_sidecar_integrity(sidecar)
    if name in ("load_session", "new_session"):
        initial = json.loads(sidecar.read_text())
        unsaved = tmp_path / "sessionless.events.jsonl"
        verify_events_sidecar_integrity(unsaved)
        row = json.loads(unsaved.read_text())
        assert set(tmp_path.glob("*.events.jsonl")) == {sidecar, unsaved}
    else:
        assert list(tmp_path.glob("*.events.jsonl")) == [sidecar]
        initial, row = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()]
    assert initial["tool_name"] == "new_session" and initial["status"] == "success"
    assert row["tool_name"] == name and row["version_before"] == before["version"]
    assert list(tmp_path.glob("*.json")) == [session] and session.read_bytes() == saved
    current = await _call_handler(handlers, "get_pipeline_state", {})
    assert current.root.isError is False and json.loads(current.root.content[0].text)["state"] == before
    return result.root, row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments", "kind", "locations"),
    (
        ("inspect_prompt_targets", {}, "missing", [["node_id"]]),
        ("inspect_prompt_targets", {"node_id": 42}, "invalid_type", [["node_id"]]),
        ("inspect_prompt_targets", {"node_id": "missing", "private_field": True}, "unexpected", [[]]),
        ("set_output", {}, "missing", [["sink_name"], ["plugin"], ["options"]]),
        ("set_output", {"sink_name": 7, "plugin": "csv", "options": {}}, "invalid_type", [["sink_name"]]),
        ("set_output", {"sink_name": "out", "plugin": "csv", "options": {}, "extra": True}, "unexpected", [[]]),
        ("set_metadata", {}, "missing", [["patch"]]),
        ("set_metadata", {"patch": {"description": 42}}, "invalid_type", [["patch", "description"]]),
        ("set_metadata", {"patch": {"name": "edit", "private_field": True}}, "unexpected", [["patch"]]),
        ("set_metadata", {"patch": {"name": "   "}}, "invalid_value", [["patch", "name"]]),
        ("set_metadata", {"patch": {"name": "   "}, "extra": True}, "unexpected", [[]]),
        ("load_session", {}, "missing", [["session_id"]]),
        ("new_session", {"name": 42}, "invalid_type", [["name"]]),
    ),
)
async def test_mcp_argument_refusal_matches_ordered_body_and_sidecar(
    tmp_path: Path, name: str, arguments: dict[str, object], kind: str, locations: list[list[str]]
) -> None:
    reply, row = await _capture(tmp_path, name, arguments)
    blank = kind == "invalid_value"
    message = {
        "missing": "Required value is missing",
        "unexpected": "Unexpected value",
        "invalid_type": "Value has invalid type",
        "invalid_value": "Value is invalid",
    }[kind]
    expected = {
        "success": False,
        "error_code": "invalid_metadata_name" if blank else "schema_validation",
        "error": (
            "Tool 'set_metadata' requires a nonblank patch.name." if blank else f"Tool '{name}' arguments do not match the declared schema."
        ),
        "validation_errors": [{"loc": loc, "msg": message, "type": kind} for loc in locations],
    }
    assert reply.model_dump(by_alias=True, exclude_none=True) == {
        "content": [{"type": "text", "text": json.dumps(expected)}],
        "isError": True,
    }
    assert row["status"] == "arg_error" and row["version_after"] is None
    assert row["error_class"] == row["error_message"] == "ToolArgumentError"
    assert row["error_category"] == ("model_validation" if blank else "schema_shape")
    projection = {"_redaction_status": "invalid_tool_arguments", "error_class": "ToolArgumentError", "field_count": len(arguments)}
    assert row["arguments_canonical"] == canonical_json(projection) and row["arguments_hash"] == stable_hash(projection)
    assert row["result_canonical"] == canonical_json(expected) and row["result_hash"] == stable_hash(expected)
    assert row["result_variant"] == row["display_result_variant"] == "argument_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "corrected", "instruction"),
    (
        ("get_expression_grammar", {}, "This tool takes no arguments. Call it with {}."),
        ("set_metadata", {"patch": {"name": "Dispatch"}}, "Remove unsupported root properties. Allowed properties: patch."),
    ),
)
async def test_mcp_retained_root_repair_executes_on_same_checkout(
    tmp_path: Path, name: str, corrected: dict[str, object], instruction: str
) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    handlers = server.request_handlers
    created = await _call_handler(handlers, "new_session", {"name": "Orders"})
    before = json.loads(created.root.content[0].text)["state"]
    refused = await _call_handler(handlers, name, {**corrected, "private_field": True})
    expected = {
        "success": False,
        "error_code": "schema_validation",
        "error": f"Tool '{name}' arguments do not match the declared schema.",
        "validation_errors": [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}],
        "repair_instruction": instruction,
    }
    assert refused.root.isError is True and refused.root.content[0].text == json.dumps(expected)
    accepted = await _call_handler(handlers, name, corrected)
    assert accepted.root.isError is False
    body = json.loads(accepted.root.content[0].text)
    assert body["success"] is True
    if name == "set_metadata":
        assert body["state"]["metadata"]["name"] == "Dispatch" and body["version"] == before["version"] + 1
    else:
        assert body["data"]["grammar"] and body["state"] == before
    (sidecar,) = tmp_path.glob("*.events.jsonl")
    verify_events_sidecar_integrity(sidecar)
    _, bad, good = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()]
    assert bad["status"] == "arg_error" and bad["version_after"] is None
    assert bad["result_canonical"] == canonical_json(expected) and bad["result_hash"] == stable_hash(expected)
    assert good["status"] == "success" and good["version_before"] == bad["version_before"] == before["version"]
    _assert_completed_sidecar_result(good, accepted.root)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "extra"),
    [
        pytest.param("set_metadata", True, id="unexpected-property"),
        pytest.param("set_metadata", 9_007_199_254_740_993, id="noncanonical-integer"),
        pytest.param("set_metadata", None, id="noncanonical-number-with-sensitive-field-name"),
        pytest.param("get_pipeline_state", None, id="field-path"),
    ],
)
async def test_mcp_protective_refusal_precedes_invalid_shape(tmp_path: Path, name: str, extra: bool | int | None) -> None:
    canary = "sk-" + "q" * 20 + "T3Bl" + "bkFJ" + "Q" * 20
    arguments = {"patch": {"name": canary}, "extra": extra} if name == "set_metadata" else {"field_path": canary + "x" * 512}
    if name == "set_metadata" and extra is None:
        arguments = {"patch": {"name": "audit", "other": float("nan")}, canary: 1}
    reply, row = await _capture(tmp_path, name, arguments)
    assert canary not in reply.model_dump_json() and canary not in json.dumps(row)
    assert row["status"] == "arg_error" and row["error_category"] == "credential_material"
    assert row["error_class"] == "CredentialMaterialRefused" and row["version_after"] is None
    (block,) = reply.content
    assert isinstance(block, TextContent)
    assert block.text.startswith('The tool call seems to contain a secret key: text starting with "sk-" (OpenAI API key)')
    assert canary not in block.text
    projection = {"_redaction_status": "invalid_tool_arguments", "error_class": "<redacted-arg-error-class>", "field_count": len(arguments)}
    assert row["arguments_canonical"] == canonical_json(projection) and row["arguments_hash"] == stable_hash(projection)
    assert row["result_canonical"] is None and row["result_hash"] is None
    assert "result_variant" not in row and row["display_result_variant"] == "argument_error"


@pytest.mark.asyncio
async def test_mcp_noncanonical_integer_without_protective_refusal_retains_body(tmp_path: Path) -> None:
    reply, row = await _capture(tmp_path, "set_metadata", {"patch": {"name": "Orders"}, "extra": 9_007_199_254_740_993})
    expected = {
        "success": False,
        "error_code": "argument_canonicalization_failed",
        "error": "Tool 'set_metadata' arguments are not canonical JSON (IntegerDomainError).",
    }
    (block,) = reply.content
    assert isinstance(block, TextContent) and block.text == json.dumps(expected)
    assert row["status"] == "arg_error" and row["error_category"] == "canonicalization"
    assert row["error_class"] == row["error_message"] == "IntegerDomainError"
    assert row["version_after"] is None
    projection = {"_redaction_status": "invalid_tool_arguments", "error_class": "IntegerDomainError", "field_count": 2}
    assert row["arguments_canonical"] == canonical_json(projection) and row["arguments_hash"] == stable_hash(projection)
    assert row["result_canonical"] == canonical_json(expected) and row["result_hash"] == stable_hash(expected)
    assert row["result_variant"] == row["display_result_variant"] == "argument_error"


@pytest.mark.asyncio
async def test_mcp_admitted_missing_node_remains_a_completed_failure(tmp_path: Path) -> None:
    reply, row = await _capture(tmp_path, "inspect_prompt_targets", {"node_id": "missing"})
    (block,) = reply.content
    assert isinstance(block, TextContent)
    body = json.loads(block.text)
    assert body["success"] is False and body["validation"]["errors"][0]["error_code"] == "node_not_found"
    assert row["status"] == "failed" and row["error_category"] is None
    assert row["version_after"] == row["version_before"] == body["version"]
    _assert_completed_sidecar_result(row, reply)
