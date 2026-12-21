"""Local registered MCP executions and their independently reloaded receipts."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from mcp.types import CallToolResult, ListToolsRequest, TextContent

from elspeth.composer_mcp import server
from elspeth.composer_mcp.audit import events_sidecar_path, verify_events_sidecar_integrity
from elspeth.composer_mcp.session import SessionManager
from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, Reach, SurfaceCapability, SurfaceKey, eligibility_for
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.binding import ToolArgumentBinding
from elspeth.web.dependencies import create_catalog_service
from tests.unit.composer_mcp.test_call_tool_audit import _call_handler
from tests.unit.web.composer.tool_dictionary.observations import (
    EvidenceObservation,
    Missing,
    Receipt,
    ResourceObservation,
    ReturnedObservation,
    StateObservation,
    StepObservation,
    ToolArgumentErrorObservation,
    VariantObservation,
    WireBlock,
    WireObservation,
)
from tests.unit.web.composer.tool_dictionary.reference_cases import assert_direct_meaning, run_direct_case


class McpDifference(StrEnum):
    NESTED_REFUSAL = "nested-domain-refusal"


@dataclass(frozen=True, slots=True)
class McpExecution:
    ref: ObservationRef
    surface: SurfaceKey
    actual: ReturnedObservation | ToolArgumentErrorObservation
    wire: WireObservation
    invocation: ComposerToolInvocation
    before: CompositionState
    after: CompositionState
    received: str
    admitted: str | None
    meaningful_fields: tuple[str, ...]
    revision: str | None
    expected_data: str | None

    def observation(self) -> VariantObservation:
        row = self.invocation
        assert row.result_canonical is not None and row.result_hash is not None
        evidence = EvidenceObservation(
            Receipt(row.arguments_canonical, row.arguments_hash, row),
            Missing.ABSENT,
            Missing.NOT_APPLICABLE,
            Receipt(row.result_canonical, row.result_hash, row),
        )
        step = StepObservation(
            row.tool_call_id,
            self.actual,
            StateObservation(self.before, self.after),
            self.received,
            self.admitted,
            self.meaningful_fields,
            self.wire,
            ResourceObservation(None, None, None),
            evidence,
        )
        return VariantObservation(self.ref, self.surface, (step,))


def _reload(path: Path, name: str) -> ComposerToolInvocation:
    """Read before save_session can add a third row. The real reader checks hashes and both tags."""
    verify_events_sidecar_integrity(path)
    loaded, row = (json.loads(line) for line in path.read_bytes().splitlines())
    assert loaded["tool_name"] == "load_session" and loaded["status"] == "success"
    assert row["tool_name"] == name and row["tool_call_id"] != loaded["tool_call_id"]
    expected = "argument_error" if row["status"] == "arg_error" else "completed"
    assert row.pop("display_result_variant") == row.pop("result_variant") == expected
    invocation = ComposerToolInvocation(
        **{
            **row,
            "started_at": datetime.fromisoformat(row["started_at"]),
            "finished_at": datetime.fromisoformat(row["finished_at"]),
            "status": ComposerToolStatus(row["status"]),
            "error_category": None if row["error_category"] is None else ToolArgumentErrorCategory(row["error_category"]),
        }
    )
    assert invocation.to_dict() == row
    return invocation


async def run_mcp_case(snapshot: RegistrarSnapshot, root: Path, tool: ToolId, case: str) -> McpExecution:
    """Run the registered tools/list and tools/call routes against a fresh checkout."""
    name = tool.value
    (surface,) = (
        row.surface
        for row in eligibility_for(snapshot, name).rows
        if row.surface.member.path is EntryPath.MCP and row.capability is SurfaceCapability.CALLABLE and row.reach is Reach.ELIGIBLE
    )
    # An independent, meaning-checked direct execution supplies the same input recipe and data control.
    direct = run_direct_case(snapshot, tool, case)[1]
    assert_direct_meaning(direct)
    manager = SessionManager(root)
    session_id = "012345abcdef"
    manager.save(session_id, direct.before)
    before = manager.checkout(session_id).state
    assert before == direct.before
    arguments = json.loads(direct.received)
    outcomes: list[ReturnedObservation | ToolArgumentErrorObservation] = []
    admitted: list[str] = []
    revisions: list[str | None] = []
    validate = server._validate_tool_arguments
    execute = server.execute_tool
    admit = ToolArgumentBinding.admit

    def observe_validation(*args: Any, **kwargs: Any) -> ToolResult | None:
        try:
            return validate(*args, **kwargs)
        except ToolArgumentError as error:
            outcomes.append(ToolArgumentErrorObservation(error))
            raise

    def observe_execution(*args: Any, **kwargs: Any) -> ToolResult:
        revisions.append(kwargs["current_state_id"])
        result = execute(*args, **kwargs)
        outcomes.append(ReturnedObservation(result))
        return result

    def observe_admission(self: ToolArgumentBinding, *args: Any, **kwargs: Any):
        bound = admit(self, *args, **kwargs)
        assert bound.tool_name == name and bound.arguments is not None
        admitted.append(bound.arguments.model_dump_json(exclude_unset=True))
        return bound

    # Fix nondeterminism at the server's inputs only. No changes to SDK responses, recorder or files.
    ids = count(1)
    ticks = count(0, 1_000_000)
    catalog = create_catalog_service()
    with pytest.MonkeyPatch.context() as source:
        source.setattr(server, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=next(ids), version=4)))
        source.setattr(server, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 1, 1, tzinfo=UTC).astimezone(tz)))
        source.setattr(server, "time", SimpleNamespace(monotonic_ns=lambda: next(ticks)))
        sdk = server.create_server(catalog, root, runtime_preflight=None, runtime_preflight_settings_hash=None)
        handlers = sdk.request_handlers
        listing = (await handlers[ListToolsRequest](ListToolsRequest(method="tools/list"))).root
        assert tuple(item.name for item in listing.tools) == snapshot.mcp
        loaded = (await _call_handler(handlers, "load_session", {"session_id": session_id})).root
        assert not loaded.isError
        with pytest.MonkeyPatch.context() as observer:
            observer.setattr(server, "_validate_tool_arguments", observe_validation)
            observer.setattr(server, "execute_tool", observe_execution)
            observer.setattr(ToolArgumentBinding, "admit", observe_admission)
            reply = (await _call_handler(handlers, name, arguments)).root
        assert type(reply) is CallToolResult
        (content,) = reply.content
        assert type(content) is TextContent
        assert reply.model_dump(by_alias=True, exclude_none=True) == {
            "content": [{"type": "text", "text": content.text}],
            "isError": reply.isError,
        }
        invocation = _reload(events_sidecar_path(root, session_id), name)
        wire = WireObservation((WireBlock("text", invocation.tool_call_id, content.text),), None, None, reply.isError, 0)
        saved = (await _call_handler(handlers, "save_session", {"session_id": session_id})).root
        assert not saved.isError
    after = SessionManager(root).checkout(session_id).state
    (actual,) = outcomes
    if type(actual) is ReturnedObservation:
        (admission,) = admitted
        (revision,) = revisions
        assert type(direct.actual) is ToolResult
        expected_data = json.dumps(deep_thaw(direct.actual.data))
    else:
        assert not admitted and not revisions
        admission = revision = expected_data = None
    assert admission == direct.admitted
    return McpExecution(
        ObservationRef(tool, case, "mcp"),
        surface,
        actual,
        wire,
        invocation,
        before,
        after,
        direct.received,
        admission,
        direct.meaningful_fields,
        revision,
        expected_data,
    )


def assert_mcp_meaning(run: McpExecution) -> McpDifference | None:
    """Check SDK, admission, persisted outcome and data separately from byte equality."""
    row = run.invocation
    name, case = run.ref.tool.value, run.ref.case_id
    (block,) = run.wire.blocks
    assert row.tool_name == name and row.tool_call_id == block.call_id
    assert row.version_before == run.before.version and row.actor == "composer-mcp:cli"
    assert row.result_canonical is not None
    assert row.result_hash == sha256(row.result_canonical.encode()).hexdigest()
    assert row.arguments_hash == sha256(row.arguments_canonical.encode()).hexdigest()
    if case == "extra":
        assert type(run.actual) is ToolArgumentErrorObservation
        assert run.admitted is None and run.after == run.before
        assert row.status is ComposerToolStatus.ARG_ERROR and row.version_after is None
        assert row.error_category is run.actual.category is ToolArgumentErrorCategory.SCHEMA_SHAPE
        assert run.wire.sdk_is_error is True
        assert json.loads(row.arguments_canonical) == {
            "_redaction_status": "invalid_tool_arguments",
            "error_class": "ToolArgumentError",
            "field_count": len(json.loads(run.received)),
        }
        assert run.actual.code == "schema_validation"
        expected_error: dict[str, object] = {
            "success": False,
            "error_code": "schema_validation",
            "error": f"Tool '{name}' arguments do not match the declared schema.",
            "validation_errors": [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}],
        }
        if name == "set_metadata":
            expected_error["repair_instruction"] = "Remove unsupported root properties. Allowed properties: patch."
        elif name == "get_expression_grammar":
            expected_error["repair_instruction"] = "This tool takes no arguments. Call it with {}."
        assert block.text == json.dumps(expected_error)
        assert row.result_canonical == canonical_json(expected_error)
        return None
    assert type(run.actual) is ReturnedObservation
    assert run.admitted is not None and json.loads(run.admitted) == json.loads(run.received)
    assert row.arguments_canonical == canonical_json(json.loads(run.received))
    assert row.version_after == run.after.version and row.error_category is None
    body = json.loads(block.text)
    assert block.text == json.dumps(body, indent=2)
    assert row.result_canonical == canonical_json(body)
    members = json.loads(run.actual.members_json)
    assert body["state"] == run.after.to_dict() == members["updated_state"]
    assert body["version"] == run.after.version
    if case == "rename":
        assert run.after == replace(run.before, metadata=replace(run.before.metadata, name="Dispatch"), version=run.before.version + 1)
    else:
        assert run.after == run.before
    if case == "missing":
        assert row.status is ComposerToolStatus.FAILED and run.wire.sdk_is_error is True
        assert body["success"] is members["success"] is False and "data" not in body
        assert body["validation"]["errors"][0]["error_code"] == "node_not_found" and "error_code" not in body
        return McpDifference.NESTED_REFUSAL
    assert row.status is ComposerToolStatus.SUCCESS and run.wire.sdk_is_error is False
    assert body["success"] is members["success"] is True
    assert run.expected_data is not None
    expected = json.loads(run.expected_data)
    if case == "multipart":
        assert type(run.revision) is str and run.revision
        expected["state_id"] = run.revision
    assert body["data"] == members["data"] == expected
    return None
