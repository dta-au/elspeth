"""One damaged session is refused; every other session on the same server keeps working."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from mcp.server import Server
from mcp.types import CallToolRequest, CallToolRequestParams, CallToolResult, TextContent

from elspeth.composer_mcp import server as composer
from elspeth.composer_mcp import session
from elspeth.composer_mcp.audit import events_sidecar_path, recovery_sidecar_path, verify_events_sidecar_integrity
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.web.composer.source_demand import (
    SOURCE_DATA_CONTRACT_DRAFT_VERSION,
    parse_source_data_contract_accepted_fields,
    source_data_contract_artifact_hash,
    source_data_contract_fields_for_demand_recompute,
)
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult

_SERVER_STOP = "Audit integrity failure. Inspect the session and audit records before restarting the Composer server."
_DAMAGED = "aaaaaaaaaaaa"
_HEALTHY = "bbbbbbbbbbbb"
_ROWS = [{"kind": "vague_term", "user_term": "cool", "draft": "Rate each row for how cool it is."}]


def _refusal(session_id: str) -> str:
    return (
        f"Session {session_id} holds damaged stored data, so this server refuses to use it. Other sessions still work: "
        f"call load_session or new_session to continue. Inspect {session_id}.json and {session_id}.events.jsonl "
        "before you restart the Composer server and load this session again."
    )


_UNSAVED_REFUSAL = {
    "success": False,
    "error": (
        "The unsaved work holds damaged data, so this server refuses to use it. "
        "Saved sessions still work: call load_session or new_session to continue."
    ),
    "code": "session_damaged",
    "session_id": None,
}


def _stored(requirements: object) -> dict[str, Any]:
    options: dict[str, object] = {"schema": {"mode": "observed"}}
    if requirements is not None:
        options["interpretation_requirements"] = requirements
    return {
        "version": 3,
        "metadata": {"name": "stored", "description": ""},
        "sources": {},
        "nodes": [
            {
                "id": "n1",
                "node_type": "transform",
                "plugin": "passthrough",
                "input": "rows",
                "on_success": "out",
                "on_error": "discard",
                "options": options,
            }
        ],
        "edges": [],
        "outputs": [],
    }


def _write_sessions(scratch: Path, damage: object = "junk") -> tuple[Path, Path]:
    damaged, healthy = scratch / f"{_DAMAGED}.json", scratch / f"{_HEALTHY}.json"
    damaged.write_text(json.dumps(_stored(damage)), encoding="utf-8")
    healthy.write_text(json.dumps(_stored(None)), encoding="utf-8")
    return damaged, healthy


def _server(scratch: Path) -> Server:
    data = scratch / "data"
    data.mkdir()
    return composer._build_stdio_server(create_catalog_service(), scratch, data)


async def _call(server: Server, name: str, /, **arguments: object) -> CallToolResult:
    request = CallToolRequest(method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments))
    result = (await server.request_handlers[CallToolRequest](request)).root
    assert isinstance(result, CallToolResult)
    return result


def _text(result: CallToolResult) -> str:
    (item,) = result.content
    assert isinstance(item, TextContent)
    return item.text


async def _ok(server: Server, name: str, /, **arguments: object) -> dict[str, Any]:
    result = await _call(server, name, **arguments)
    assert not result.isError, _text(result)
    body = json.loads(_text(result))
    assert isinstance(body, dict) and body["success"] is True
    return body


def _assert_refused(result: CallToolResult, session_id: str = _DAMAGED) -> None:
    assert result.isError
    assert json.loads(_text(result)) == {
        "success": False,
        "error": _refusal(session_id),
        "code": "session_damaged",
        "session_id": session_id,
    }


async def _load_for_late_damage(server: Server) -> None:
    # Simulate damage that only becomes visible after admission. Restore the
    # real reader before any operation on the working copy.
    with patch.object(session, "refuse_unregistered_stored_decision_reviews"):
        await _ok(server, "load_session", session_id=_DAMAGED)


async def _find_damage(server: Server) -> None:
    await _load_for_late_damage(server)
    found = await _call(server, "patch_node_options", node_id="n1", patch={"interpretation_requirements": _ROWS})
    _assert_refused(found)


def _rows(scratch: Path, session_id: str) -> list[dict[str, Any]]:
    path = events_sidecar_path(scratch, session_id)
    verify_events_sidecar_integrity(path)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


_DECISION = {
    "id": "i",
    "kind": "pipeline_decision",
    "user_term": "drop_raw_html_fields",
    "status": "pending",
    "draft": "Drop the raw HTML fields.",
    "event_id": None,
    "accepted_value": None,
    "accepted_artifact_hash": None,
    "resolved_prompt_template_hash": None,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    ["junk", ["junk"], _ROWS, [_DECISION | {"user_term": 5}], [_DECISION | {"user_term": "unregistered"}]],
    ids=["not-rows", "not-mapping", "missing-fields", "wrong-type", "unknown-term"],
)
async def test_review_damage_refuses_checkout_before_replacing_healthy_work(tmp_path: Path, damage: object) -> None:
    damaged, healthy = _write_sessions(tmp_path, damage)
    stored = damaged.read_bytes()
    healthy.write_text(json.dumps(_stored([_DECISION])), encoding="utf-8")
    server = _server(tmp_path)
    await _ok(server, "load_session", session_id=_HEALTHY)
    await _ok(server, "set_metadata", patch={"name": "unsaved edit"})
    for name in ("load_session", "delete_session"):
        _assert_refused(await _call(server, name, session_id=_DAMAGED))
    assert damaged.read_bytes() == stored
    assert [(row["tool_name"], row["status"]) for row in _rows(tmp_path, _DAMAGED)] == [
        ("load_session", "failed"),
        ("delete_session", "failed"),
    ]
    listed = await _ok(server, "list_sessions")
    assert {row["session_id"] for row in listed["data"]["sessions"]} == {_DAMAGED, _HEALTHY}
    await _ok(server, "save_session", session_id=_HEALTHY)
    assert json.loads(healthy.read_text(encoding="utf-8"))["metadata"]["name"] == "unsaved edit"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    ["junk", ["junk"], [{"id": "i", "kind": "vague_term", "user_term": 5, "status": "pending", "draft": "d"}]],
    ids=["not-rows", "row-not-mapping", "term-not-text"],
)
async def test_damaged_session_is_refused_while_healthy_session_keeps_working(tmp_path: Path, damage: object) -> None:
    damaged, healthy = _write_sessions(tmp_path, damage)
    server = _server(tmp_path)
    stored = damaged.read_bytes()

    await _find_damage(server)

    # The damaged session stays the working session, so nothing may read or save it.
    for name, arguments in (
        ("get_pipeline_state", {}),
        ("set_metadata", {"patch": {"name": "changed"}}),
        ("preview_pipeline", {}),
        ("generate_yaml", {}),
        ("save_session", {"session_id": _DAMAGED}),
        ("load_session", {"session_id": _DAMAGED}),
        ("delete_session", {"session_id": _DAMAGED}),
    ):
        _assert_refused(await _call(server, name, **arguments))
    assert damaged.read_bytes() == stored

    # The list still works and does not present the damaged composition.
    listed = await _ok(server, "list_sessions")
    assert {row["session_id"] for row in listed["data"]["sessions"]} == {_DAMAGED, _HEALTHY}
    assert "state" not in listed

    # The other session loads, edits, previews and saves on the same server.
    loaded = await _ok(server, "load_session", session_id=_HEALTHY)
    assert loaded["state"]["nodes"][0]["id"] == "n1"
    await _ok(server, "set_metadata", patch={"name": "healthy edit"})
    await _ok(server, "preview_pipeline")
    await _ok(server, "save_session", session_id=_HEALTHY)
    assert json.loads(healthy.read_text(encoding="utf-8"))["metadata"]["name"] == "healthy edit"
    created = await _ok(server, "new_session", name="created later")
    await _ok(server, "set_metadata", patch={"name": "created edit"})
    await _ok(server, "delete_session", session_id=created["data"]["session_id"])

    # Leaving and returning does not clear the refusal.
    for name in ("load_session", "delete_session"):
        _assert_refused(await _call(server, name, session_id=_DAMAGED))
    assert damaged.read_bytes() == stored


@pytest.mark.asyncio
async def test_damage_and_each_refusal_are_recorded_with_the_damaged_session(tmp_path: Path) -> None:
    _write_sessions(tmp_path)
    server = _server(tmp_path)
    await _find_damage(server)
    refused = await _call(server, "get_pipeline_state")
    _assert_refused(refused)

    loaded, finding, refusal = _rows(tmp_path, _DAMAGED)
    assert (loaded["tool_name"], loaded["status"]) == ("load_session", "success")
    # The call that finds the damage is refused and recorded like the later ones, and names the cause.
    assert (finding["tool_name"], finding["error_class"]) == ("patch_node_options", "AuditIntegrityError")
    assert (refusal["tool_name"], refusal["error_class"]) == ("get_pipeline_state", None)
    for row in (finding, refusal):
        assert row["status"] == "failed"
        assert json.loads(row["result_canonical"]) == json.loads(_text(refused))
        assert row["version_before"] == row["version_after"] == 3


@pytest.mark.asyncio
async def test_working_session_can_be_deleted_from_a_damaged_checkout_only_when_healthy(tmp_path: Path) -> None:
    damaged, healthy = _write_sessions(tmp_path)
    server = _server(tmp_path)
    await _find_damage(server)
    deleted = await _ok(server, "delete_session", session_id=_HEALTHY)
    assert "state" not in deleted
    assert not healthy.exists() and damaged.exists()
    _assert_refused(await _call(server, "get_pipeline_state"))


_CARD: dict[str, Any] = {
    "contract_version": SOURCE_DATA_CONTRACT_DRAFT_VERSION,
    "kind": "source_data_contract",
    "demanded_fields": ["a"],
    "sample_header": None,
    "missing_from_sample": [],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("card", ["junk", json.dumps(_CARD | {"contract_version": 2})], ids=["junk", "version-2"])
async def test_damaged_acknowledgement_found_by_preview_blocks_only_its_session(tmp_path: Path, card: str) -> None:
    damaged, _healthy = _write_sessions(tmp_path)
    state = _stored(None)
    state["sources"] = {
        "src": {
            "plugin": "csv",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {
                "path": "in.csv",
                "schema": {"mode": "observed"},
                "interpretation_requirements": [
                    {
                        "id": "contract",
                        "kind": "source_data_contract",
                        "user_term": "source_data_contract",
                        "status": "resolved",
                        "draft": card,
                        "accepted_value": card,
                        "accepted_artifact_hash": source_data_contract_artifact_hash(("a",)),
                        "resolved_prompt_template_hash": None,
                        "settled_by_opt_out": False,
                        "event_id": "event",
                    }
                ],
            },
        }
    }
    state["outputs"] = [
        {
            "name": "out",
            "plugin": "json",
            "options": {"path": "out.json", "schema": {"mode": "observed"}, "collision_policy": "fail_if_exists"},
            "on_write_failure": "discard",
        }
    ]
    damaged.write_text(json.dumps(state), encoding="utf-8")
    server = _server(tmp_path)
    await _ok(server, "load_session", session_id=_DAMAGED)
    _assert_refused(await _call(server, "preview_pipeline"))
    await _ok(server, "load_session", session_id=_HEALTHY)
    await _ok(server, "preview_pipeline")


@pytest.mark.parametrize(
    "card",
    [
        "junk",
        "[]",
        "{}",
        *(
            json.dumps(_CARD | change)
            for change in (
                {"contract_version": SOURCE_DATA_CONTRACT_DRAFT_VERSION - 1},
                {"contract_version": SOURCE_DATA_CONTRACT_DRAFT_VERSION + 1},
                {"kind": "other"},
                {"demanded_fields": "a"},
                {"demanded_fields": []},
                {"sample_header": "a"},
                {"missing_from_sample": "a"},
                {"missing_from_sample": ["a"]},
            )
        ),
    ],
)
def test_every_damaged_acknowledgement_is_attributed_to_the_session(card: str) -> None:
    with pytest.raises(AuditIntegrityError) as raised:
        parse_source_data_contract_accepted_fields(card)
    assert raised.value.damaged_session_state is True


def test_acknowledgement_with_another_hash_is_attributed_to_the_session() -> None:
    with pytest.raises(AuditIntegrityError) as raised:
        source_data_contract_fields_for_demand_recompute(json.dumps(_CARD), "0" * 64)
    assert raised.value.damaged_session_state is True


def _session_damage() -> AuditIntegrityError:
    return AuditIntegrityError("private diagnostic", damaged_session_state=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "target"), [("preview_pipeline", "validate_pipeline"), ("get_pipeline_state", "execute_tool")])
@pytest.mark.parametrize(
    ("wrap", "scoped"),
    [
        (lambda leaf: leaf, True),
        (lambda leaf: ExceptionGroup("group", [ValueError("ordinary"), ExceptionGroup("nested", [leaf])]), True),
        (lambda leaf: ExceptionGroup("group", [leaf, ExceptionGroup("nested", [AuditIntegrityError("other")])]), False),
    ],
    ids=["direct", "nested", "mixed-with-unattributed"],
)
async def test_only_damage_attributed_to_session_state_is_scoped(
    tmp_path: Path, name: str, target: str, wrap: Callable[[Exception], Exception], scoped: bool
) -> None:
    _write_sessions(tmp_path)
    server = _server(tmp_path)
    await _ok(server, "load_session", session_id=_HEALTHY)
    with patch.object(composer, target, side_effect=wrap(_session_damage())):
        failed = await _call(server, name)
    other = await _call(server, "new_session")
    if scoped:
        _assert_refused(failed, _HEALTHY)
        assert not other.isError
    else:
        assert failed.isError and _text(failed) == _SERVER_STOP
        assert other.isError and _text(other) == _SERVER_STOP


def _assert_unsaved_work_refused(result: CallToolResult) -> None:
    assert result.isError
    assert json.loads(_text(result)) == _UNSAVED_REFUSAL


@pytest.mark.asyncio
@pytest.mark.parametrize("way_on", ["load_session", "new_session"])
async def test_damage_left_as_unsaved_work_blocks_only_that_work(tmp_path: Path, way_on: str) -> None:
    damaged, _healthy = _write_sessions(tmp_path)
    server = _server(tmp_path)
    await _load_for_late_damage(server)
    # Deleting the current session leaves its composition as unsaved work.
    await _ok(server, "delete_session", session_id=_DAMAGED)
    assert not damaged.exists()
    _assert_unsaved_work_refused(await _call(server, "patch_node_options", node_id="n1", patch={"interpretation_requirements": _ROWS}))
    for name, arguments in (("get_pipeline_state", {}), ("save_session", {"session_id": "cccccccccccc"}), ("preview_pipeline", {})):
        _assert_unsaved_work_refused(await _call(server, name, **arguments))
    assert "state" not in await _ok(server, "list_sessions")

    entered = await _ok(server, way_on, **({"session_id": _HEALTHY} if way_on == "load_session" else {}))
    session_id = entered["data"]["session_id"]
    assert [(row["tool_name"], row["status"]) for row in _rows(tmp_path, "sessionless")] == [
        ("patch_node_options", "failed"),
        ("get_pipeline_state", "failed"),
        ("preview_pipeline", "failed"),
        ("list_sessions", "success"),
    ]
    assert [(row["tool_name"], row["status"]) for row in _rows(tmp_path, "cccccccccccc")] == [("save_session", "failed")]
    assert [(row["tool_name"], row["status"]) for row in _rows(tmp_path, session_id)] == [(way_on, "success")]
    await _ok(server, "set_metadata", patch={"name": "sound"})
    await _ok(server, "save_session", session_id=session_id)
    # Sound unsaved work is not refused for the damage of the work before it.
    await _ok(server, "delete_session", session_id=session_id)
    await _ok(server, "get_pipeline_state")


@pytest.mark.asyncio
async def test_unlock_failure_after_unlink_records_deletion_and_clears_checkout(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    fcntl = pytest.importorskip("fcntl")
    flock = fcntl.flock

    def fail_unlock(fd: int, operation: int) -> None:
        if operation == fcntl.LOCK_UN:
            raise OSError("unlock failed")
        flock(fd, operation)

    server = _server(tmp_path)
    session_id = (await _ok(server, "new_session"))["data"]["session_id"]
    with patch.object(fcntl, "flock", fail_unlock):
        receipt = await _ok(server, "delete_session", session_id=session_id)
    assert receipt["data"]["session_id"] == session_id
    assert not (tmp_path / f"{session_id}.json").exists()
    assert "unlock failed" in caplog.text
    deletion = _rows(tmp_path, session_id)[-1]
    assert (deletion["tool_name"], deletion["status"]) == ("delete_session", "success")
    assert json.loads(deletion["result_canonical"]) == receipt
    refused = await _call(server, "save_session", session_id=session_id)
    assert refused.isError
    body = json.loads(_text(refused))
    assert body["code"] == "session_checkout_mismatch" and body["active_session_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["new_session", "load_session", "list_sessions", "delete_session"])
async def test_damage_found_by_a_tool_that_does_not_read_the_working_session_stops_the_server(tmp_path: Path, name: str) -> None:
    """These tools act on other sessions, so the working session is not known to be the damaged one."""
    _write_sessions(tmp_path)
    server = _server(tmp_path)
    await _ok(server, "load_session", session_id=_HEALTHY)
    arguments = {"session_id": _DAMAGED} if name in ("load_session", "delete_session") else {}
    with patch.object(composer, "_dispatch_session_tool", side_effect=_session_damage()):
        failed = await _call(server, name, **arguments)
    assert failed.isError and _text(failed) == _SERVER_STOP
    refused = await _call(server, "get_pipeline_state")
    assert refused.isError and _text(refused) == _SERVER_STOP


@pytest.mark.asyncio
@pytest.mark.parametrize("embedded", [False, True], ids=["sidecar", "host-recorder"])
async def test_damage_that_cannot_be_recorded_stops_the_server(tmp_path: Path, embedded: bool) -> None:
    _write_sessions(tmp_path)
    recorder = composer.JsonlEventRecorder(tmp_path, lambda: _DAMAGED) if embedded else None
    server = composer.create_server(
        create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None, recorder=recorder
    )
    await _load_for_late_damage(server)
    with patch.object(composer.JsonlEventRecorder, "record", side_effect=OSError("private recorder diagnostic")):
        failed = await _call(server, "patch_node_options", node_id="n1", patch={"interpretation_requirements": _ROWS})
    assert failed.isError and _text(failed) == _SERVER_STOP
    refused = await _call(server, "load_session", session_id=_HEALTHY)
    assert refused.isError and _text(refused) == _SERVER_STOP


class _HeldPreflight:
    def __init__(self, fault: Exception | None = None) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.fault = fault

    async def __call__(self, _state: object) -> ValidationResult:
        self.started.set()
        await self.release.wait()
        if self.fault is not None:
            raise self.fault
        return ValidationResult(
            is_valid=True,
            checks=[],
            errors=[],
            readiness=ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[]),
        )

    def server(self, scratch: Path) -> Server:
        return composer.create_server(
            create_catalog_service(),
            scratch,
            runtime_preflight=self,
            runtime_preflight_settings_hash="test",
            runtime_preflight_timeout_seconds=60,
        )


@pytest.mark.asyncio
async def test_waiting_preview_of_the_damaged_session_is_refused(tmp_path: Path) -> None:
    _write_sessions(tmp_path)
    preflight = _HeldPreflight()
    server = preflight.server(tmp_path)
    await _load_for_late_damage(server)
    preview = asyncio.create_task(_call(server, "preview_pipeline"))
    await asyncio.wait_for(preflight.started.wait(), timeout=30)
    found = await _call(server, "patch_node_options", node_id="n1", patch={"interpretation_requirements": _ROWS})
    _assert_refused(found)
    await _ok(server, "load_session", session_id=_HEALTHY)
    with patch.object(composer, "_dispatch_tool") as dispatch:
        preflight.release.set()
        refused = await preview
        dispatch.assert_not_called()
    _assert_refused(refused)
    assert [(row["tool_name"], row["status"]) for row in _rows(tmp_path, _DAMAGED)][-1] == ("preview_pipeline", "failed")


@pytest.mark.asyncio
async def test_waiting_preview_of_a_healthy_session_survives_damage_elsewhere(tmp_path: Path) -> None:
    _write_sessions(tmp_path)
    preflight = _HeldPreflight()
    server = preflight.server(tmp_path)
    await _ok(server, "load_session", session_id=_HEALTHY)
    preview = asyncio.create_task(_call(server, "preview_pipeline"))
    await asyncio.wait_for(preflight.started.wait(), timeout=30)
    await _find_damage(server)
    preflight.release.set()
    completed = await preview
    assert not completed.isError and json.loads(_text(completed))["success"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("unsaved", [False, True], ids=["saved", "unsaved"])
async def test_preview_damage_is_attributed_to_the_session_it_started_in(tmp_path: Path, unsaved: bool) -> None:
    """A preview can report damage after another session became the working one."""
    _write_sessions(tmp_path, None)
    preflight = _HeldPreflight(_session_damage())
    server = preflight.server(tmp_path)
    if not unsaved:
        await _ok(server, "load_session", session_id=_DAMAGED)
    preview = asyncio.create_task(_call(server, "preview_pipeline"))
    await asyncio.wait_for(preflight.started.wait(), timeout=30)
    await _ok(server, "load_session", session_id=_HEALTHY)
    preflight.release.set()
    failed = await preview
    after = await _call(server, "get_pipeline_state")
    assert not after.isError
    if unsaved:
        _assert_unsaved_work_refused(failed)
        await _ok(server, "delete_session", session_id=_HEALTHY)
        await _ok(server, "get_pipeline_state")
    else:
        _assert_refused(failed)
        _assert_refused(await _call(server, "load_session", session_id=_DAMAGED))


def _named(name: str) -> str:
    return json.dumps({**_stored(None), "metadata": {"name": name, "description": ""}})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("[" * 200_000, "invalid JSON"),
        ('{"a":' * 200_000, "invalid JSON"),
        ('{"version":' + "9" * 5_000 + "}", "invalid JSON"),
        (_named("\ud800"), "not canonical JSON"),
        (json.dumps({**_stored(None), "version": 10**30}), "not canonical JSON"),
        (json.dumps(_stored(None)).replace('"observed"', "NaN"), "invalid JSON"),
    ],
    ids=["deep-array", "deep-object", "long-integer", "lone-surrogate", "large-version", "not-a-number"],
)
async def test_unreadable_session_file_blocks_only_itself(tmp_path: Path, content: str, reason: str) -> None:
    damaged, _healthy = _write_sessions(tmp_path)
    damaged.write_text(content, encoding="utf-8")
    server = _server(tmp_path)

    listed = await _ok(server, "list_sessions")
    assert [row["session_id"] for row in listed["data"]["sessions"]] == [_HEALTHY]

    refused = await _call(server, "load_session", session_id=_DAMAGED)
    assert refused.isError
    assert _text(refused).startswith(f"Corrupt session file for {_DAMAGED}: {reason}")
    assert "9" * 100 not in _text(refused)

    await _ok(server, "load_session", session_id=_HEALTHY)
    assert damaged.read_text(encoding="utf-8") == content


def _events_refusal(session_id: str) -> str:
    return (
        f"The event file of session {session_id} cannot be written, so this server refuses to use the session. Other sessions "
        f"still work: call load_session or new_session to continue. The records it refused are in {session_id}.events.recovered.jsonl. "
        "Inspect both files before you restart the Composer server and load this session again."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("found_by", ["load_session", "set_metadata", "preview_pipeline"])
async def test_event_file_that_refuses_a_record_blocks_only_its_session(tmp_path: Path, found_by: str) -> None:
    # The stored compositions are sound; only one event file is bad.
    damaged, _healthy = _write_sessions(tmp_path, None)
    server = _server(tmp_path)
    if found_by != "load_session":
        await _ok(server, "load_session", session_id=_DAMAGED)
        events_sidecar_path(tmp_path, _DAMAGED).unlink()
    events_sidecar_path(tmp_path, _DAMAGED).mkdir()
    stored = damaged.read_bytes()

    arguments: dict[str, dict[str, object]] = {"load_session": {"session_id": _DAMAGED}, "set_metadata": {"patch": {"name": "x"}}}
    found = await _call(server, found_by, **arguments.get(found_by, {}))
    # The call ran and is on record, so its own result stands.
    assert json.loads(_text(found))["success"] is True
    for name, refused_arguments in (
        ("get_pipeline_state", {}),
        ("save_session", {"session_id": _DAMAGED}),
        ("load_session", {"session_id": _DAMAGED}),
    ):
        refused = await _call(server, name, **refused_arguments)
        assert refused.isError and str(tmp_path) not in _text(refused)
        body = json.loads(_text(refused))
        assert (body["code"], body["session_id"], body["error"]) == ("session_damaged", _DAMAGED, _events_refusal(_DAMAGED))
    assert damaged.read_bytes() == stored

    await _ok(server, "load_session", session_id=_HEALTHY)
    await _ok(server, "set_metadata", patch={"name": "healthy edit"})
    await _ok(server, "save_session", session_id=_HEALTHY)

    recovered = recovery_sidecar_path(tmp_path, _DAMAGED)
    verify_events_sidecar_integrity(recovered)
    assert [json.loads(line)["tool_name"] for line in recovered.read_text(encoding="utf-8").splitlines()] == [
        found_by,
        "get_pipeline_state",
        "save_session",
        "load_session",
    ]
    assert [row["tool_name"] for row in _rows(tmp_path, _HEALTHY)] == ["load_session", "set_metadata", "save_session"]


@pytest.mark.asyncio
async def test_a_store_that_takes_no_record_stops_the_server_without_naming_a_path(tmp_path: Path) -> None:
    _write_sessions(tmp_path, None)
    server = _server(tmp_path)
    await _ok(server, "load_session", session_id=_DAMAGED)
    events_sidecar_path(tmp_path, _DAMAGED).unlink()
    events_sidecar_path(tmp_path, _DAMAGED).mkdir()
    recovery_sidecar_path(tmp_path, _DAMAGED).mkdir()
    for name, arguments in (("get_pipeline_state", {}), ("load_session", {"session_id": _HEALTHY})):
        refused = await _call(server, name, **arguments)
        assert refused.isError and _text(refused) == _SERVER_STOP
