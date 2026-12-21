"""Compare the shared Web candidate with a registered MCP dispatch and its durable receipt."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from elspeth.composer_mcp.audit import events_sidecar_path, verify_events_sidecar_integrity
from elspeth.composer_mcp.server import create_server
from elspeth.composer_mcp.session import SessionManager
from elspeth.contracts.composer_paths import McpConfiguredRootAuthority
from elspeth.contracts.hashing import canonical_json, stable_hash
from elspeth.web.composer.state import CompositionState, OutputSpec
from elspeth.web.composer.tools import execute_tool
from elspeth.web.dependencies import create_catalog_service
from tests.unit.composer_mcp.test_call_tool_audit import _call_handler
from tests.unit.web.composer.test_output_rejection_contracts import _context
from tests.unit.web.composer.test_tools import _empty_state

_POLICY = "file_sink_write_policy_invalid"
_OPTIONS = "plugin_options_invalid"
_PATH = "sink_path_policy_invalid"


def _candidate(case: str) -> tuple[str, dict[str, Any], CompositionState]:
    options: dict[str, Any] = {"path": "outputs/out.csv", "schema": {"mode": "observed"}, "mode": "write"}
    sink: dict[str, Any] = {"sink_name": "main", "plugin": "csv", "options": options, "on_write_failure": "discard"}
    state = _empty_state()
    if case.startswith("patch"):
        saved = OutputSpec(name="main", plugin="csv", options={**options, "collision_policy": "auto_increment"}, on_write_failure="discard")
        patch: dict[str, Any] = {"collision_policy": None}
        if case == "patch-remove-schema":
            patch["schema"] = None
        if case == "patch-retain":
            patch = {"path": "outputs/updated.csv"}
        target = "absent" if case == "patch-missing" else "main"
        return "patch_output_options", {"sink_name": target, "patch": patch}, state.with_output(saved)
    if case.startswith("bulk"):
        source = {
            "plugin": "csv",
            "on_success": "main",
            "options": {"path": "blobs/test-session/input.csv", "schema": {"mode": "observed"}},
            "on_validation_failure": "discard",
        }
        if case == "bulk-omitted":
            del sink["options"]
        elif case == "bulk-empty":
            sink["options"] = {}
        elif case == "bulk-blank":
            sink["on_write_failure"] = ""
        outputs = [sink, {**sink, "sink_name": "other"}] if case == "bulk-two" else [sink]
        return "set_pipeline", {"source": source, "nodes": [], "edges": [], "outputs": outputs}, state
    if case == "new-route":
        del sink["on_write_failure"]
    elif case == "new-empty":
        sink["options"] = {}
    elif case in ("new-mode", "new-valid"):
        options["collision_policy"] = "auto_increment"
        if case == "new-mode":
            del options["mode"]
    return "set_output", sink, state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("new", _POLICY),
        ("new-no-root", _PATH),
        ("new-route", "failure_route_required"),
        ("new-empty", _OPTIONS),
        ("new-mode", _POLICY),
        ("new-valid", None),
        ("patch", _POLICY),
        ("patch-no-root", _PATH),
        ("patch-remove-schema", _OPTIONS),
        ("patch-missing", "output_not_found"),
        ("patch-retain", None),
        ("bulk", _POLICY),
        ("bulk-omitted", _OPTIONS),
        ("bulk-empty", _OPTIONS),
        ("bulk-two", _POLICY),
        ("bulk-blank", "failure_route_required"),
    ],
)
async def test_file_sink_admission(tmp_path: Path, case: str, expected: str | None) -> None:
    name, arguments, state = _candidate(case)
    rooted = not case.endswith("-no-root")
    context = _context()
    web = execute_tool(
        name,
        arguments,
        state,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
        data_dir=str(tmp_path) if rooted else None,
        session_id="test-session" if rooted else None,
        validate_arguments=True,
        require_data_dir_for_paths=True,
        require_explicit_file_sink_policy=True,
        raise_schema_argument_errors=True,
    )
    manager = SessionManager(tmp_path)
    sid, _ = manager.new_session()
    manager.save(sid, state)
    server = create_server(
        create_catalog_service(),
        tmp_path,
        runtime_preflight=None,
        runtime_preflight_settings_hash=None,
        mcp_root_authority=McpConfiguredRootAuthority(tmp_path) if rooted else None,
    )
    handlers = server.request_handlers
    loaded = (await _call_handler(handlers, "load_session", {"session_id": sid})).root
    assert not loaded.isError
    reply = (await _call_handler(handlers, name, arguments)).root
    text = reply.content[0].text
    payload = json.loads(text)
    assert text == json.dumps(payload, indent=2)
    assert reply.isError is (expected is not None)
    assert payload["success"] is web.success is (expected is None)
    current = (await _call_handler(handlers, "get_pipeline_state", {})).root
    assert not current.isError
    assert json.loads(current.content[0].text)["state"] == payload["state"] == web.updated_state.to_dict()
    path = events_sidecar_path(tmp_path, sid)
    verify_events_sidecar_integrity(path)
    _, record, _ = [json.loads(line) for line in path.read_text().splitlines()]
    assert record["tool_name"] == name and record["status"] == ("success" if expected is None else "failed")
    assert record["version_before"] == state.version and record["version_after"] == web.updated_state.version
    assert record["result_canonical"] == canonical_json(payload)
    assert record["result_hash"] == stable_hash(payload)
    assert payload["validation"] == web.to_dict()["validation"]
    if expected is None:
        assert web.updated_state.version == state.version + 1
        assert web.updated_state.outputs[0].options["collision_policy"] == "auto_increment"
        return
    assert web.updated_state is state
    components = ["output:absent" if case == "patch-missing" else "output:main"]
    if case == "bulk-two":
        components.append("output:other")
    errors = payload["validation"]["errors"]
    rejected = [entry for entry in errors if entry["component"] == "rejected_mutation"]
    assert [(entry["error_code"], entry["rejected_component"]) for entry in rejected] == [(expected, component) for component in components]
    if expected == _POLICY:
        assert ("must set mode explicitly" if case == "new-mode" else "must set collision_policy explicitly") in errors[0]["message"]
    if expected == _OPTIONS:
        assert ("Missing options." in errors[0]["message"]) is (case == "bulk-omitted")


@pytest.mark.parametrize(
    ("rooted", "require_explicit", "success"), [(False, False, True), (False, True, False), (True, False, False), (True, True, False)]
)
def test_direct_policy_can_tighten_but_never_relax_rooted_dispatch(
    tmp_path: Path, rooted: bool, require_explicit: bool, success: bool
) -> None:
    name, arguments, state = _candidate("new")
    context = _context()
    result = execute_tool(
        name,
        arguments,
        state,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
        data_dir=str(tmp_path) if rooted else None,
        session_id="test-session" if rooted else None,
        require_explicit_file_sink_policy=require_explicit,
    )
    assert result.success is success
    if not success:
        assert result.updated_state is state and result.validation.errors[0].error_code == _POLICY


@pytest.mark.parametrize("flag", [None, 0, "false"])
def test_write_policy_requires_a_boolean(flag: object) -> None:
    with pytest.raises(TypeError, match="require_explicit_file_sink_policy must be a bool"):
        _context(require_explicit_file_sink_policy=flag)
