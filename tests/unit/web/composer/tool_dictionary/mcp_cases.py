"""Local registered MCP executions and their independently reloaded receipts."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import anyio
import pytest
from mcp.shared.memory import create_client_server_memory_streams
from mcp.shared.message import SessionMessage
from mcp.types import (
    INVALID_PARAMS,
    LATEST_PROTOCOL_VERSION,
    CallToolResult,
    JSONRPCError,
    JSONRPCMessage,
    JSONRPCResponse,
    TextContent,
)

from elspeth.composer_mcp import server
from elspeth.composer_mcp.audit import events_sidecar_path, verify_events_sidecar_integrity
from elspeth.composer_mcp.session import SessionManager
from elspeth.contracts.composer_audit import ComposerToolInvocation, ComposerToolStatus, ToolArgumentErrorCategory
from elspeth.contracts.composer_planner_audit import ComposerPlannerAttempt
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import canonical_json
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tool_admission import AdmissionCapture
from elspeth.web.composer.tool_dictionary.checker import RegistrarSnapshot
from elspeth.web.composer.tool_dictionary.eligibility import EntryPath, Reach, SurfaceCapability, SurfaceKey, eligibility_for
from elspeth.web.composer.tool_dictionary.owners import ToolId
from elspeth.web.composer.tool_dictionary.records import ObservationRef
from elspeth.web.composer.tools._common import ToolResult
from elspeth.web.composer.tools.binding import ToolArgumentBinding
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.tool_dictionary.drafts import draft_of
from tests.unit.web.composer.tool_dictionary.instructions import instructed_arguments
from tests.unit.web.composer.tool_dictionary.metadata_cases import EDITS, REFUSALS
from tests.unit.web.composer.tool_dictionary.observations import (
    EvidenceObservation,
    FrameBoundary,
    Missing,
    Receipt,
    RefusedFrameObservation,
    ResourceObservation,
    ReturnedObservation,
    StateObservation,
    StepObservation,
    ToolArgumentErrorObservation,
    VariantObservation,
    WireBlock,
    WireObservation,
    check_capture,
    made,
)
from tests.unit.web.composer.tool_dictionary.reference_cases import assert_direct_meaning, run_direct_case
from tests.unit.web.composer.tool_dictionary.web_cases import _sequence

_SESSION = "012345abcdef"
_CONTROL = "get_expression_grammar"
# A request that sends null for the arguments, and one that leaves them out. Both ask for a call without arguments.
_WITHOUT_ARGUMENTS: dict[str, str | None] = {"null-arguments": "null", "left-out": None}

type _Ask = Callable[[str, dict[str, Any]], Awaitable[JSONRPCResponse | JSONRPCError]]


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
    received: str | None
    admitted: str | None
    meaningful_fields: tuple[str, ...]
    revision: str | None
    expected_data: str | None
    # The case of this one call. A sequence of calls has a name of its own.
    sent: str

    def observation(self) -> VariantObservation:
        row = self.invocation
        assert row.result_canonical is not None and row.result_hash is not None
        evidence = EvidenceObservation(
            Receipt(row.arguments_canonical, row.arguments_hash, row),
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
            _RESOURCES,
            evidence,
        )
        return VariantObservation(self.ref, self.surface, (step,))


def _reload(path: Path, name: str) -> tuple[ComposerToolInvocation, ...]:
    """Read before save_session can add another row. The real reader checks hashes and both tags."""
    verify_events_sidecar_integrity(path)
    loaded, *rows = (json.loads(line) for line in path.read_bytes().splitlines())
    assert loaded["tool_name"] == "load_session" and loaded["status"] == "success"
    ids = [loaded["tool_call_id"], *(row["tool_call_id"] for row in rows)]
    assert len(ids) == len(set(ids))
    return tuple(_invocation(row, name, loaded["tool_call_id"]) for row in rows)


# The cases whose arguments are not an object. Null is none of them: it counts as an empty object.
FRAMES = frozenset({"array", "text-arguments", "number-arguments"})
# The MCP server has no session store, so that there is nothing to count. Both recorders below hold that no
# call leaves the record of a planner's attempt.
_RESOURCES = ResourceObservation(Missing.NOT_MEASURED, Missing.NOT_MEASURED, Missing.ABSENT, Missing.ABSENT)


def _invocation(row: dict[str, Any], name: str, loaded_id: str) -> ComposerToolInvocation:
    assert row["tool_name"] == name and row["tool_call_id"] != loaded_id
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


@asynccontextmanager
async def _client(sdk: Any) -> AsyncIterator[_Ask]:
    """Talk to the server over the SDK's own transport, so that each request is read as that of any client."""
    ids = count(1)
    async with (
        create_client_server_memory_streams() as ((receive, send), (server_receive, server_send)),
        anyio.create_task_group() as group,
    ):
        group.start_soon(sdk.run, server_receive, server_send, sdk.create_initialization_options())

        async def tell(message: dict[str, Any]) -> None:
            await send.send(SessionMessage(JSONRPCMessage.model_validate({"jsonrpc": "2.0", **message})))

        async def ask(method: str, params: dict[str, Any]) -> JSONRPCResponse | JSONRPCError:
            number = next(ids)
            await tell({"id": number, "method": method, "params": params})
            reply = await receive.receive()
            assert type(reply) is SessionMessage
            root = reply.message.root
            assert isinstance(root, (JSONRPCResponse, JSONRPCError)) and root.id == number
            return root

        hello = {"protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "contract", "version": "1"}}
        assert type(await ask("initialize", hello)) is JSONRPCResponse
        await tell({"method": "notifications/initialized"})
        yield ask
        group.cancel_scope.cancel()


def _result(reply: JSONRPCResponse | JSONRPCError) -> CallToolResult:
    assert type(reply) is JSONRPCResponse
    return CallToolResult.model_validate(reply.result)


async def _load(ask: _Ask) -> None:
    assert _result(await ask("tools/call", {"name": "load_session", "arguments": {"session_id": _SESSION}})).isError is False


async def _save(ask: _Ask) -> None:
    assert _result(await ask("tools/call", {"name": "save_session", "arguments": {"session_id": _SESSION}})).isError is False


def _recorded_tools(root: Path) -> list[str]:
    path = events_sidecar_path(root, _SESSION)
    verify_events_sidecar_integrity(path)
    return [json.loads(line)["tool_name"] for line in path.read_bytes().splitlines()]


def _surface(snapshot: RegistrarSnapshot, name: str) -> SurfaceKey:
    (surface,) = (
        row.surface
        for row in eligibility_for(snapshot, name).rows
        if row.surface.member.path is EntryPath.MCP and row.capability is SurfaceCapability.CALLABLE and row.reach is Reach.ELIGIBLE
    )
    return surface


def _working(copies: list[object]) -> CompositionState:
    """The draft that the server works on now."""
    copy = copies[-1]
    assert type(copy) is server._WorkingSnapshot
    return copy.state


def assert_saved_draft(described: CompositionState, saved: CompositionState) -> None:
    """The saved session holds the draft that the server worked on after the last call."""
    assert described == saved


async def run_mcp_case(snapshot: RegistrarSnapshot, root: Path, tool: ToolId, case: str) -> McpExecution:
    """Run the registered tools/list and tools/call routes against a fresh checkout."""
    (run,) = await run_mcp_calls(snapshot, root, tool, case)
    return run


async def run_mcp_calls(snapshot: RegistrarSnapshot, root: Path, tool: ToolId, case: str) -> tuple[McpExecution, ...]:
    """Send the calls of one case in turn to one server."""
    name = tool.value
    surface = _surface(snapshot, name)
    # An independent, meaning-checked direct execution of each call supplies the same input recipe and data control.
    cases = _sequence(name, case)
    draft = draft_of(case, "mcp")
    controls = [run_direct_case(snapshot, tool, "read" if sent in _WITHOUT_ARGUMENTS else sent, draft=draft)[1] for sent in cases]
    for control in controls:
        assert_direct_meaning(control)
    manager = SessionManager(root)
    manager.save(_SESSION, draft)
    before = manager.checkout(_SESSION).state
    assert before == draft
    outcomes: list[ReturnedObservation | ToolArgumentErrorObservation] = []
    admitted: list[str] = []
    taken: list[tuple[str | None, str | None]] = []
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
        start = len(admitted)
        capture = kwargs["admission"]
        assert isinstance(capture, AdmissionCapture)
        try:
            result = execute(*args, **kwargs)
        except ToolArgumentError as error:
            # The tool's own model refused what the schema admits.
            outcomes.append(ToolArgumentErrorObservation(error))
            raise
        (seen,) = admitted[start:] if len(admitted) > start else (None,)
        check_capture(capture, seen)
        taken.append((seen, kwargs["current_state_id"]))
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
    # The server works on a copy of the saved draft, and makes a new one for each change of it.
    working: list[CompositionState] = []
    with (
        pytest.MonkeyPatch.context() as source,
        made(server._WorkingSnapshot) as copies,
        made(ComposerPlannerAttempt) as attempts,
    ):
        source.setattr(server, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=next(ids), version=4)))
        source.setattr(server, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 1, 1, tzinfo=UTC).astimezone(tz)))
        source.setattr(server, "time", SimpleNamespace(monotonic_ns=lambda: next(ticks)))
        sdk = server.create_server(catalog, root, runtime_preflight=None, runtime_preflight_settings_hash=None)
        async with _client(sdk) as ask:
            listing = await ask("tools/list", {})
            assert type(listing) is JSONRPCResponse
            assert tuple(item["name"] for item in listing.result["tools"]) == snapshot.mcp
            await _load(ask)
            working.append(_working(copies))
            replies: list[CallToolResult] = []
            received: list[str | None] = []
            with pytest.MonkeyPatch.context() as observer:
                observer.setattr(server, "_validate_tool_arguments", observe_validation)
                observer.setattr(server, "execute_tool", observe_execution)
                observer.setattr(ToolArgumentBinding, "admit", observe_admission)
                for sent, control in zip(cases, controls, strict=True):
                    raw = _WITHOUT_ARGUMENTS[sent] if sent in _WITHOUT_ARGUMENTS else control.received
                    if replies and replies[-1].isError:
                        # The repaired call is the one that the refusal asks for.
                        (told,), last = replies[-1].content, received[-1]
                        assert type(told) is TextContent and last is not None
                        repaired = instructed_arguments(json.loads(told.text), json.loads(last))
                        assert repaired is not None, "the refusal does not say which call to make"
                        raw = json.dumps(repaired)
                    received.append(raw)
                    params = {"name": name} if raw is None else {"name": name, "arguments": json.loads(raw)}
                    answer = await ask("tools/call", params)
                    working.append(_working(copies))
                    replies.append(_result(answer))
                    (content,) = replies[-1].content
                    assert type(answer) is JSONRPCResponse and type(content) is TextContent
                    told_all = {"content": [{"type": "text", "text": content.text}], "isError": replies[-1].isError}
                    assert answer.result == told_all, "the answer says more than its one text"
            invocations = _reload(events_sidecar_path(root, _SESSION), name)
            await _save(ask)
        wires = []
        for reply, invocation in zip(replies, invocations, strict=True):
            (content,) = reply.content
            assert type(content) is TextContent
            wires.append(WireObservation((WireBlock("text", invocation.tool_call_id, content.text),), None, None, reply.isError, 0))
    after = SessionManager(root).checkout(_SESSION).state
    assert working[0] == before and not attempts
    runs = []
    for index, (actual, wire, invocation, control, sent, raw) in enumerate(
        zip(outcomes, wires, invocations, controls, cases, received, strict=True)
    ):
        admission = revision = expected_data = None
        if type(actual) is ReturnedObservation:
            admission, revision = taken.pop(0)
            assert type(control.actual) is ToolResult
            expected_data = json.dumps(deep_thaw(control.actual.data))
        assert admission == control.admitted
        runs.append(
            McpExecution(
                ObservationRef(tool, case, "mcp"),
                surface,
                actual,
                wire,
                invocation,
                working[index],
                working[index + 1],
                None if raw is None else json.dumps(json.loads(raw), separators=(",", ":")),
                admission,
                control.meaningful_fields,
                revision,
                expected_data,
                sent,
            )
        )
    assert not taken
    assert_saved_draft(working[-1], after)
    return tuple(runs)


async def run_mcp_frame(snapshot: RegistrarSnapshot, root: Path, tool: ToolId, case_id: str, raw: str) -> VariantObservation:
    """Send a tools/call request whose arguments are not an object. A read after it shows that the session keeps records."""
    arguments = json.loads(raw)
    assert type(arguments) is not dict
    manager = SessionManager(root)
    manager.save(_SESSION, draft_of(case_id, "mcp"))
    before = manager.checkout(_SESSION).state
    sdk = server.create_server(create_catalog_service(), root, runtime_preflight=None, runtime_preflight_settings_hash=None)
    executed = Mock(wraps=server._dispatch_tool)
    with pytest.MonkeyPatch.context() as observer, made(ComposerPlannerAttempt) as attempts:
        observer.setattr(server, "_dispatch_tool", executed)
        async with _client(sdk) as ask:
            await _load(ask)
            executed.reset_mock()
            refused = await ask("tools/call", {"name": tool.value, "arguments": arguments})
            assert type(refused) is JSONRPCError
            executed.assert_not_called()
            kept = _recorded_tools(root)
            # The refused request does not end the session, and the next call is recorded as ever.
            assert _result(await ask("tools/call", {"name": _CONTROL, "arguments": {}})).isError is False
            assert (kept, _recorded_tools(root)) == (["load_session"], ["load_session", _CONTROL])
            await _save(ask)
    assert not attempts
    after = SessionManager(root).checkout(_SESSION).state
    step = StepObservation(
        str(refused.id),
        RefusedFrameObservation(FrameBoundary.MCP_REQUEST, str(refused.error.code), refused.error.message),
        StateObservation(before, after),
        raw,
        None,
        (),
        None,
        _RESOURCES,
        EvidenceObservation(Missing.ABSENT, Missing.ABSENT),
    )
    return VariantObservation(ObservationRef(tool, case_id, "mcp"), _surface(snapshot, tool.value), (step,))


def assert_mcp_frame_meaning(variant: VariantObservation) -> None:
    (step,) = variant.steps
    assert type(step.actual) is RefusedFrameObservation and step.actual.code == str(INVALID_PARAMS)
    assert step.state.before_json == step.state.after_json


def assert_mcp_meaning(run: McpExecution) -> McpDifference | None:
    """Check SDK, admission, persisted outcome and data separately from byte equality."""
    row = run.invocation
    name, case = run.ref.tool.value, run.sent
    if case in _WITHOUT_ARGUMENTS:
        assert run.received == _WITHOUT_ARGUMENTS[case]
        arguments: Any = {}
    else:
        assert run.received is not None
        arguments = json.loads(run.received)
    (block,) = run.wire.blocks
    assert row.tool_name == name and row.tool_call_id == block.call_id
    assert row.version_before == run.before.version and row.actor == "composer-mcp:cli" and row.cache_hit is False
    assert row.result_canonical is not None
    assert row.result_hash == sha256(row.result_canonical.encode()).hexdigest()
    assert row.arguments_hash == sha256(row.arguments_canonical.encode()).hexdigest()
    if case == "extra" or (name == "set_metadata" and case in REFUSALS):
        assert type(run.actual) is ToolArgumentErrorObservation
        assert run.admitted is None and run.after == run.before
        assert row.status is ComposerToolStatus.ARG_ERROR and row.version_after is None
        assert row.error_category is run.actual.category
        assert run.actual.category is (REFUSALS[case].category if name == "set_metadata" else ToolArgumentErrorCategory.SCHEMA_SHAPE)
        assert run.wire.sdk_is_error is True
        assert json.loads(row.arguments_canonical) == {
            "_redaction_status": "invalid_tool_arguments",
            "error_class": "ToolArgumentError",
            "field_count": len(arguments),
        }
        expected_error: dict[str, object] = {
            "success": False,
            "error_code": "schema_validation",
            "error": f"Tool '{name}' arguments do not match the declared schema.",
            "validation_errors": [{"loc": [], "msg": "Unexpected value", "type": "unexpected"}],
        }
        if name == "set_metadata":
            expected_error = REFUSALS[case].body()
        elif name == "get_expression_grammar":
            expected_error["repair_instruction"] = "This tool takes no arguments. Call it with {}."
        assert run.actual.code == expected_error["error_code"]
        assert block.text == json.dumps(expected_error)
        assert row.result_canonical == canonical_json(expected_error)
        return None
    assert type(run.actual) is ReturnedObservation
    assert run.admitted is not None and json.loads(run.admitted) == arguments
    assert row.arguments_canonical == canonical_json(arguments)
    assert row.version_after == run.after.version and row.error_category is None
    body = json.loads(block.text)
    assert block.text == json.dumps(body, indent=2)
    assert row.result_canonical == canonical_json(body)
    members = json.loads(run.actual.members_json)
    assert body["state"] == run.after.to_dict() == members["updated_state"]
    assert body["version"] == run.after.version
    if name == "set_metadata":
        assert run.after == replace(run.before, metadata=EDITS[case].applied(run.before.metadata), version=run.before.version + 1)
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
    if name == "set_metadata":
        expected = EDITS[case].receipt(run.before.metadata)
    if case == "multipart":
        assert type(run.revision) is str and run.revision
        expected["state_id"] = run.revision
    assert body["data"] == members["data"] == expected
    return None
