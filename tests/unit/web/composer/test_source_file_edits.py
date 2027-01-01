"""File and source edits through the Composer dispatcher."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from elspeth.web.composer.state import CompositionState
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.sessions.graph_recovery import checkpoint_data
from elspeth.web.sessions.models import blobs_table
from tests.helpers.composer_operations import message_body, submit_and_settle
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web import test_interpretation_state_source_data_contract as contracts
from tests.unit.web.composer import test_blob_inline_tools as inline
from tests.unit.web.composer import test_decision_rows_stay_owed as decisions
from tests.unit.web.composer import test_file_inject_upload_only_tool_parity as inject
from tests.unit.web.composer import test_inline_prompt_limit as prompts
from tests.unit.web.composer import test_source_demand as demand
from tests.unit.web.composer import test_source_rebind_keeps_description as files
from tests.unit.web.composer.test_set_pipeline_candidate import _session_with_user_message
from tests.unit.web.composer.tool_contracts import test_edits as edits
from tests.unit.web.composer.tool_dictionary.session_store import stored_draft
from tests.unit.web.composer.tools import test_gate_check_verdict as gates
from tests.unit.web.sessions.test_retry_after_unencodable_tool_call import _REPLY, _scripted_app

blob_env = inline.blob_env


@pytest.mark.parametrize("tool", ["update_blob", "delete_blob"])
def test_uploaded_files_stay_intact(blob_env: Any, tool: str) -> None:
    key = files._upload_csv(blob_env, "orders.csv", "total\n5\n")
    args = {"blob_id": key}
    if tool == "update_blob":
        args["content"] = "total\n7\n"
    state = inline._empty_state()
    result = inline.execute_tool(
        tool,
        args,
        state,
        inline._catalog(),
        data_dir=blob_env["data_dir"],
        session_engine=blob_env["engine"],
        session_id=blob_env["session_id"],
        session_operation_context=blob_env["operation"],
        session_operation_authority=blob_env["authority"],
        user_message_id="user-message-1",
        user_message_content="total\n7\n",
    )
    assert not result.success and result.updated_state == state
    message = result.validation.errors[0].message
    assert "belongs to the user" in message and "page" in message
    assert ("create_blob" in message) == (tool == "update_blob")
    with blob_env["engine"].connect() as conn:
        row = conn.execute(select(blobs_table).where(blobs_table.c.id == key)).one()
    assert row.status == "ready" and Path(row.storage_path).read_bytes() == b"total\n5\n"


@pytest.mark.parametrize("tool", ["wire_blob_inline_ref", "patch_node_options"])
@pytest.mark.parametrize("size", [262144, 262145])
def test_prompt_file_bytes(blob_env: Any, tool: str, size: int) -> None:
    content = "x" * size
    key = files._upload_csv(blob_env, "instructions.csv", content)
    marker = {"blob_ref": key, "mode": "inline_content", "sha256": sha256(content.encode()).hexdigest()}
    args = (
        {"field_path": "node:classify.options.system_prompt", "blob_id": key}
        if tool == "wire_blob_inline_ref"
        else {"node_id": "classify", "patch": {"system_prompt": marker}}
    )
    state = inline._inline_ref_state()
    result = files._execute(tool, args, state, blob_env)
    if size == 262144:
        assert result.success, result.validation.errors
        assert result.updated_state.nodes[0].options["system_prompt"] == marker
    else:
        assert not result.success and result.updated_state == state
        message = result.validation.errors[0].message
        assert result.validation.errors[0].error_code == "prompt_file_too_large"
        assert "262145" in message and "262144" in message


def _wide_draft() -> CompositionState:
    state = demand._fan_in_state({f"src_{i}": demand._csv_source(demand._observed("id")) for i in range(10)})
    queue, step = state.nodes
    return replace(state, nodes=(queue, replace(step, plugin="passthrough", options=edits.OBSERVED)))


def _accepted_draft() -> CompositionState:
    fields = [f"f{i}" for i in range(50)]
    state = demand._fan_in_state({f"src_{i}": demand._csv_source(contracts._resolved_contract_options(fields)) for i in range(10)})
    queue, step = state.nodes
    return replace(state, nodes=(queue, replace(step, plugin="passthrough", options={**edits.OBSERVED, "required_input_fields": fields})))


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_wide_source_turn_saves_previous_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accepted: bool) -> None:
    draft = _accepted_draft() if accepted else _wide_draft()
    app, turns = _scripted_app(tmp_path, monkeypatch)
    service = app.state.session_service
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/api/sessions", json={"title": "Wide sources"})
        sid = UUID(created.json()["id"])
        with fenced_operation_context(app.state.session_engine, str(sid)) as context:
            head = await service.save_composition_state(
                sid, checkpoint_data(draft), provenance="session_seed", session_operation_context=context
            )
        turns.script = [
            ("set_metadata", {"patch": {"name": "Keep me"}}),
            (
                "patch_node_options",
                {"node_id": "rate", "patch": {"required_input_fields": [f"f{i}" for i in range(60 if accepted else 101)]}},
            ),
            # Explain the partial result, then respond to both preflight reminders for this unfinished graph.
            _REPLY,
            _REPLY,
            _REPLY,
        ]
        settled = await submit_and_settle(
            client,
            app,
            path=f"/api/sessions/{sid}/messages",
            body=message_body("Rename this pipeline to Keep me and change the required fields.", state_id=head.id),
        )
        assert settled.final.json()["status"] == "completed", settled.final.text
        assert "Declare explicit source schemas" in turns.requests[2]
        assert "source_data_contract_analysis_limit_exceeded" in turns.requests[2]
        saved = await stored_draft(service, sid)
        assert saved.metadata.name == "Keep me"
        assert saved.nodes == draft.nodes


def test_wide_source_edit_keeps_previous_call(blob_env: Any) -> None:
    state = _wide_draft()
    first = files._execute("set_metadata", {"patch": {"name": "Keep me"}}, state, blob_env)
    assert first.success, first.validation.errors
    result = files._execute(
        "patch_node_options",
        {"node_id": "rate", "patch": {"required_input_fields": [f"f{i}" for i in range(101)]}},
        first.updated_state,
        blob_env,
    )
    assert not result.success and result.updated_state == first.updated_state
    assert "explicit" in result.validation.errors[0].message and "schema" in result.validation.errors[0].message


def test_routing_to_wide_sources_refuses_only_the_rewire(blob_env: Any) -> None:
    state = _wide_draft()
    queue, step = state.nodes
    options = {**step.options, "required_input_fields": [f"f{i}" for i in range(101)]}
    state = replace(state, nodes=(queue, replace(step, input="other", options=options)))
    result = files._execute(
        "upsert_node", {"id": step.id, "node_type": "transform", "routing_only": True, "input": queue.id}, state, blob_env
    )
    assert not result.success and result.updated_state == state
    assert result.validation.errors[0].error_code == "source_data_contract_analysis_limit_exceeded"
    assert "explicit source schemas" in result.validation.errors[0].message


def test_rebind_replaces_stored_failure_route(blob_env: Any) -> None:
    key = files._upload_csv(blob_env, "one.csv", "order\n1\n")
    args = files._arguments("set_source_from_blob", "orders", key)
    args["options"]["on_validation_failure"] = "discard"
    first = files._execute("set_source_from_blob", args, inline._empty_state(), blob_env)
    assert first.success, first.validation.errors
    other = files._upload_csv(blob_env, "two.csv", "order\n2\n")
    result = files._execute(
        "set_source_from_blob",
        {"source_name": "orders", "blob_id": other, "on_success": "rows", "on_validation_failure": "bad"},
        first.updated_state,
        blob_env,
    )
    assert result.success, result.validation.errors
    source = result.updated_state.sources["orders"]
    assert source.on_validation_failure == "bad" and "on_validation_failure" not in source.options


def test_edge_requires_existing_producer(blob_env: Any) -> None:
    state = edits.draft("upsert_edge")
    result = files._execute(
        "upsert_edge", {"id": "side", "from_node": "missing", "to_node": "main", "edge_type": "on_success"}, state, blob_env
    )
    assert not result.success and result.updated_state == state
    assert all(name in result.validation.errors[0].message for name in ("missing", "orders", "prep", "step", "returns", "source"))


@pytest.mark.parametrize("schema_key", ["schema", "schema_config"])
def test_preview_checks_observed_gate(blob_env: Any, schema_key: str) -> None:
    key = files._upload_csv(blob_env, "amount.csv", "amount\n1\n2\n")
    args = files._arguments("set_source_from_blob", "source", key)
    args.update(options={schema_key: {"mode": "observed"}}, on_success="rows")
    state = decisions._state(gates._gate("row['amount'] > 1", on_true="main", on_false="main"))
    bound = files._execute("set_source_from_blob", args, state, blob_env)
    assert bound.success, bound.validation.errors
    result = files._execute("preview_pipeline", {}, bound.updated_state, blob_env)
    assert result.success, result.validation.errors
    assert isinstance(result.data, Mapping)
    findings = result.data["proof_diagnostics"]
    assert isinstance(findings, Sequence)
    assert any(isinstance(d, Mapping) and d["code"] == gates._MISMATCH and d["severity"] == "blocking" for d in findings), findings


@pytest.mark.parametrize("tool", ["set_source_from_blob", "set_source_from_blobs"])
@pytest.mark.parametrize("target", ["main", "raw"])
def test_drawn_edge_follows_file(blob_env: Any, tool: str, target: str) -> None:
    state = edits.draft("set_source")
    key = files._upload_csv(blob_env, "orders.csv", "order\n1\n")
    args = files._arguments(tool, "orders", key)
    args["on_success"] = target
    result = files._execute(tool, args, state, blob_env)
    assert result.success, result.validation.errors
    side, *rest = state.edges
    expected = (replace(side, to_node="main"), *rest) if target == "main" else tuple(rest)
    assert result.updated_state.edges == expected
    assert any("side" in hint.text for hint in result.post_call_hints)


def test_quota_refusal_stores_no_files(tmp_path: Path) -> None:
    engine, sid, args, ctx = prompts._mixed_prompt_call(tmp_path, two_prompts=True)
    result = prompts._run_mixed_prompt(engine, sid, args, ctx, quota=900)
    assert not result.success and result.validation.errors[0].error_code == "blob_quota_exceeded"
    with engine.connect() as conn:
        assert conn.execute(select(blobs_table.c.filename)).all() == []
    assert not list((tmp_path / "blobs" / sid).glob("*"))
    assert all(
        word in result.validation.errors[0].message
        for word in ("Storage quota exceeded. 0 bytes used", "1210 bytes needed", "900 bytes", "Shorten")
    )


def test_set_pipeline_checks_new_prompt_bytes(tmp_path: Path) -> None:
    engine, sid, args, ctx = prompts._mixed_prompt_call(tmp_path)
    args["nodes"][0]["options"]["prompt_template"]["inline_blob"]["content"] = "é" * 131072 + "!"
    result = prompts._run_mixed_prompt(engine, sid, args, ctx, quota=500000)
    assert not result.success
    message = result.validation.errors[0].message
    assert "262145" in message and "262144" in message and "65536" in message, message


@pytest.mark.parametrize("tool", ["wire_blob_inline_ref", "patch_node_options"])
@pytest.mark.parametrize("size", [65536, 65537, 262145])
def test_template_limit(blob_env: Any, tool: str, size: int) -> None:
    content = "x" * size
    key = files._upload_csv(blob_env, "template.csv", content)
    marker = {"blob_ref": key, "mode": "inline_content", "sha256": sha256(content.encode()).hexdigest()}
    args = (
        {"field_path": "node:classify.options.prompt_template", "blob_id": key}
        if tool == "wire_blob_inline_ref"
        else {"node_id": "classify", "patch": {"prompt_template": marker}}
    )
    state = inline._inline_ref_state()
    result = files._execute(tool, args, state, blob_env)
    if size == 65536:
        assert result.success, result.validation.errors
    else:
        assert not result.success and result.updated_state == state
        assert all(s in result.validation.errors[0].message for s in (str(size), "65536", "262144"))


def test_disconnect_and_delete(blob_env: Any) -> None:
    created = inline._create_blob(blob_env, filename="p.txt", content="Rate the row", llm_authored=True)
    assert created.success and isinstance(created.data, Mapping)
    key = created.data["blob_id"]
    wired = files._execute(
        "wire_blob_inline_ref", {"field_path": "node:classify.options.system_prompt", "blob_id": key}, inline._inline_ref_state(), blob_env
    )
    assert wired.success
    result = files._execute("delete_blob", {"blob_id": key}, wired.updated_state, blob_env)
    assert not result.success
    [error] = result.validation.errors
    assert error.error_code == "blob_bound_delete"
    assert "create_blob" in error.message and "connect the new file" in error.message
    assert "later turn" in error.message
    patch = files._execute(
        "patch_node_options", {"node_id": "classify", "patch": {"system_prompt": "Rate each row."}}, wired.updated_state, blob_env
    )
    assert patch.success and patch.validation.is_valid, patch.validation.errors
    deleted = files._execute("delete_blob", {"blob_id": key}, patch.updated_state, blob_env)
    assert deleted.success and deleted.validation.is_valid


def test_connect_replacement_prompt(blob_env: Any) -> None:
    original = inject._upload(blob_env)
    target = "node:classify.options.system_prompt"
    wired = files._execute(
        "wire_blob_inline_ref", {"field_path": target, "blob_id": original["blob_ref"]}, inline._inline_ref_state(), blob_env
    )
    assert wired.success
    refusal = inline.execute_tool(
        "update_blob",
        {"blob_id": original["blob_ref"], "content": "New instructions"},
        wired.updated_state,
        inline._catalog(),
        data_dir=blob_env["data_dir"],
        session_engine=blob_env["engine"],
        session_id=blob_env["session_id"],
        session_operation_context=blob_env["operation"],
        session_operation_authority=blob_env["authority"],
        user_message_id="user-message-1",
        user_message_content="New instructions",
    )
    assert not refusal.success and "create_blob" in refusal.validation.errors[0].message
    replacement = inline._create_blob(blob_env, content="New instructions", llm_authored=True)
    assert replacement.success and isinstance(replacement.data, Mapping)
    connected = files._execute(
        "wire_blob_inline_ref", {"field_path": target, "blob_id": replacement.data["blob_id"]}, wired.updated_state, blob_env
    )
    assert connected.success and connected.validation.is_valid, connected.validation.errors
    assert connected.updated_state.nodes[0].options["system_prompt"]["blob_ref"] == replacement.data["blob_id"] != original["blob_ref"]


def test_inject_replacement_requires_upload(tmp_path: Path) -> None:
    engine, sid, mid = _session_with_user_message()
    (tmp_path / "blobs").mkdir()
    env = {"engine": engine, "session_id": sid, "data_dir": str(tmp_path), "authority": SQLiteLocalSessionOperationAuthority(engine)}
    with fenced_operation_context(engine, sid) as operation:
        original = inject._upload({**env, "operation": operation})
        state = inject._state(inject._node("inject", inject._options(original)))
        result = inline.execute_tool(
            "update_blob",
            {"blob_id": original["blob_ref"], "content": "new"},
            state,
            inline._catalog(),
            data_dir=str(tmp_path),
            session_engine=engine,
            session_id=sid,
            session_operation_context=operation,
            session_operation_authority=env["authority"],
            user_message_id=mid,
            user_message_content="new",
        )
    assert not result.success
    message = result.validation.errors[0].message
    assert "upload the changed file" in message and "create_blob" not in message
    with fenced_operation_context(engine, sid) as operation:
        blob_env = {**env, "operation": operation}
        new = inject._upload(blob_env, content="new")
        wired = inject._execute(
            "wire_blob_inline_ref", {"field_path": "node:inject.options.files.invoice.content", "blob_id": new["blob_ref"]}, state, blob_env
        )
    assert wired.success and wired.validation.is_valid, wired.validation.errors
    assert wired.updated_state.nodes[0].options["files"]["invoice"]["content"] == new


def test_output_is_not_a_producer(blob_env: Any) -> None:
    state = edits.draft("upsert_edge")
    result = files._execute(
        "upsert_edge", {"id": "side", "from_node": "main", "to_node": "step", "edge_type": "on_success"}, state, blob_env
    )
    assert not result.success and result.updated_state == state
    assert "'main' is an output and cannot produce rows" in result.validation.errors[0].message
