"""Source approvals follow the exact rows shown by the Composer card."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import litellm
import openai
import pytest
from sqlalchemy import select

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.bounded_json import JSON_MAX_TOTAL_UTF8_BYTES
from elspeth.web.execution.retained_inputs import read_retained_input
from elspeth.web.execution.service import RunBridgeUnsettledError
from elspeth.web.interpretation_state import strip_authoring_options
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import blobs_table, session_operation_fences_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.helpers import execution_custody
from tests.helpers.composer_operations import message_body, submit_and_settle
from tests.helpers.session_fences import acquire_operation_context
from tests.integration.web.composer.test_source_questions_survive_model_rewrites import _pipeline, _Session, _session

execution_fixture = execution_custody.execution_fixture
ORIGINAL = "colour,size\nviolet,small\n"
CHANGED = "colour,size\nyellow,large\n"
Call = tuple[str, dict[str, Any]]


def _connect(blob_id: str) -> Call:
    return "set_source_from_blob", {
        "blob_id": blob_id,
        "on_success": "rows",
        "on_validation_failure": "discard",
        "options": {"schema": {"mode": "fixed", "fields": ["colour: str", "size: str"]}},
    }


def _create(rows: str) -> Call:
    return "create_blob", {"filename": "colours.csv", "mime_type": "text/csv", "content": rows}


async def _head(s: _Session) -> str:
    response = await s.client.get(f"{s.url}/state")
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def _turn(s: _Session, request: str, *calls: Call | str, fail: bool = False) -> list[dict[str, Any]]:
    """Script provider choices, reading the tool replies that reach the next call."""
    answers = []
    steps = iter(calls)

    async def provider(**kwargs: Any) -> Any:
        if kwargs["model"] == s.app.state.settings.composer_advisor_model:
            return await s.provider(**kwargs)
        messages = kwargs["messages"]
        if messages[-1]["role"] == "tool":
            answers.append(json.loads(messages[-1]["content"]))
        call = next(steps, None)
        if call is None:
            if fail:
                raise openai.BadRequestError(
                    "Stopped", response=httpx.Response(400, request=httpx.Request("POST", "https://test")), body=None
                )
            message = {"role": "assistant", "content": "Please check the file."}
        else:
            if call == "connect new":
                call = _connect(answers[-1]["data"]["blob_id"])
            assert isinstance(call, tuple)
            message = s.provider._tool_message(*call)
        return litellm.ModelResponse(
            model=kwargs["model"],
            choices=[{"index": 0, "message": message, "finish_reason": "tool_calls" if call else "stop"}],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(litellm, "acompletion", provider)
        settled = await submit_and_settle(s.client, s.app, path=f"{s.url}/messages", body=message_body(request, state_id=await _head(s)))
    assert settled.final.json()["status"] == ("failed" if fail else "completed"), settled.final.text
    assert len(answers) >= len(calls), answers
    return answers


async def _approve(s: _Session, rows: str) -> str:
    [card] = await s.cards()
    assert card["kind"] == "invented_source"
    assert card["llm_draft"] == rows
    response = await s.client.post(f"{s.url}/interpretations/{card['id']}/resolve", json={"choice": "accepted_as_drafted"})
    assert response.status_code == 200, response.text
    await _ready(s)
    return await _head(s)


async def _ready(s: _Session) -> None:
    result = await s.client.post(f"{s.url}/validate")
    assert result.status_code == 200 and result.json()["readiness"]["execution_ready"], result.text
    assert await s.cards() == []


async def _start(s: _Session) -> tuple[str, str]:
    s.app.state.execution_service._blob_service = s.app.state.blob_service
    await s.answer_source_card()
    await _ready(s)
    answers = await _turn(s, "Invent some colours and use them.", _create(ORIGINAL), "connect new")
    assert answers[0]["success"] and answers[1]["success"], answers
    return answers[0]["data"]["blob_id"], await _approve(s, ORIGINAL)


async def _run(s: _Session, rows: str, *, relative_output: str | None = None) -> UUID:
    executed = await s.client.post(f"{s.url}/execute")
    assert executed.status_code == 202, executed.text
    run_id = UUID(executed.json()["run_id"])
    async with asyncio.timeout(60):
        while (run := await s.app.state.session_service.get_run(run_id)).status in {"running", "pending", "queued"}:
            await asyncio.sleep(0.02)
    assert run.status == "completed", run
    path = Path(s.app.state.settings.data_dir) / (relative_output or f"outputs/{s.session_id}/result.csv")
    with path.open(newline="") as stream:
        assert list(csv.reader(stream)) == list(csv.reader(rows.splitlines()))
    return run_id


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", [False, True])
async def test_restored_source_matches_the_reviewed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture, gone: bool
) -> None:
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, upload):
        assert upload
        blob, approved = await _start(s)
        assert (await _turn(s, "Connect my upload.", _connect(upload)))[0]["success"]
        await _ready(s)
        if gone:
            deleted = await s.client.delete(f"{s.url}/blobs/{blob}")
            assert deleted.status_code == 204, deleted.text
        else:
            edit = await _turn(s, "Change the unused file.", ("update_blob", {"blob_id": blob, "content": CHANGED}))
            assert edit[0]["success"], edit
        restored = await s.client.post(f"{s.url}/state/revert", json={"operation_id": str(uuid4()), "state_id": approved})
        assert restored.status_code == 200, restored.text
        executed = await s.client.post(f"{s.url}/execute")
        checked = await s.client.post(f"{s.url}/validate")
        assert checked.status_code == 200, checked.text
        assert (executed.status_code, checked.json()["readiness"]["execution_ready"]) == (422, False)
        for result in (checked.json(), executed.json()["detail"]):
            [error] = result["errors"]
            assert error["component_id"] == "source"
            reason = "is missing" if gone else "has changed"
            request = "create a new file and connect it" if gone else "reconnect the file"
            assert error["message"] == f"Source 'source' {reason}. Ask Composer to {request} to 'source', then review the rows."
        assert await s.cards() == []
        if gone:
            await _turn(s, "Create a new file and connect it to 'source'.", _create(CHANGED), "connect new")
        else:
            await _turn(s, "Reconnect the file to 'source'.", _connect(blob))
        await _approve(s, CHANGED)
        await _run(s, CHANGED)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["update_blob", "delete_blob"])
async def test_failed_turn_keeps_the_published_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture, tool: str
) -> None:
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, upload):
        assert upload
        blob, approved = await _start(s)
        args = {"blob_id": blob}
        if tool == "update_blob":
            args["content"] = CHANGED
        replies = await _turn(s, "Connect my upload and tidy up.", _connect(upload), (tool, args), fail=True)
        assert replies[0]["success"] and not replies[1]["success"], replies
        assert "create_blob" in replies[1]["validation"]["errors"][0]["message"]
        assert await _head(s) == approved
        await _ready(s)
        await _run(s, ORIGINAL)


@pytest.mark.asyncio
async def test_new_file_can_be_connected_in_the_same_turn_at_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution_fixture
) -> None:
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, upload):
        assert upload
        blob, _ = await _start(s)
        composer = s.app.state.composer_service
        inventory = await s.client.get(f"{s.url}/blobs")
        assert inventory.status_code == 200, inventory.text
        used = sum(item["size_bytes"] for item in inventory.json())
        composer._settings = composer._settings.model_copy(update={"max_blob_storage_per_session_bytes": used + len(CHANGED.encode())})
        replies = await _turn(
            s,
            "Change your colours.",
            _connect(upload),
            ("update_blob", {"blob_id": blob, "content": CHANGED}),
            _create(CHANGED),
            "connect new",
        )
        assert [r["success"] for r in replies[:4]] == [True, False, True, True], replies
        assert "create_blob" in replies[1]["validation"]["errors"][0]["message"]
        assert replies[2]["data"]["blob_id"] != blob
        await _approve(s, CHANGED)
        extra = await _turn(s, "Make another file.", _create(ORIGINAL))
        assert not extra[0]["success"] and "quota" in str(extra[0]).lower()
        removed = await _turn(s, "Delete your first file.", ("delete_blob", {"blob_id": blob}))
        assert removed[0]["success"], removed
        await _ready(s)
        await _run(s, CHANGED)


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_binding_mode", [False, True])
async def test_missing_file_reference_requires_a_new_connection(tmp_path, monkeypatch, execution_fixture, keep_binding_mode):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        await _start(s)
        service = s.app.state.session_service
        document = state_from_record(await service.get_current_state(s.session_id)).to_dict()
        options = document["sources"]["source"]["options"]
        del options["blob_ref"]
        if not keep_binding_mode:
            assert options.pop("mode") == "bind_source"
        async with acquire_operation_context(service, s.session_id, SessionOperationKind.COMPOSE) as context:
            await service.save_composition_state(
                s.session_id,
                CompositionStateData(
                    sources=document["sources"],
                    nodes=document["nodes"],
                    edges=document["edges"],
                    outputs=document["outputs"],
                    metadata_=document["metadata"],
                    is_valid=False,
                ),
                provenance="tool_call",
                session_operation_context=context,
            )
        result = await s.client.post(f"{s.url}/execute")
        assert result.status_code == 422, result.text
        [error] = result.json()["detail"]["errors"]
        if keep_binding_mode:
            assert "mode: Extra inputs are not permitted" in error["message"]
        else:
            assert "Source 'source' is missing." in error["message"]
        await _turn(s, "Create a new file and connect it to 'source'.", _create(CHANGED), "connect new")
        await _approve(s, CHANGED)
        await _run(s, CHANGED)


@pytest.mark.asyncio
async def test_reconnect_names_only_the_changed_source(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, upload):
        assert upload
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        [created, *_] = await _turn(s, "Invent another set of colours.", _create(ORIGINAL))
        blob = created["data"]["blob_id"]
        tool, args = _connect(blob)
        args.update(source_name="extra", on_success="main")
        replies = await _turn(s, "Use those colours as extra.", (tool, args))
        assert replies[0]["success"], replies
        approved = await _approve(s, ORIGINAL)
        assert (await _turn(s, "Disconnect extra.", ("clear_source", {"source_name": "extra"})))[0]["success"]
        edit = await _turn(s, "Change the unused file.", ("update_blob", {"blob_id": blob, "content": CHANGED}))
        assert edit[0]["success"], edit
        restored = await s.client.post(f"{s.url}/state/revert", json={"operation_id": str(uuid4()), "state_id": approved})
        assert restored.status_code == 200, restored.text
        result = await s.client.post(f"{s.url}/validate")
        [error] = result.json()["errors"]
        assert error["component_id"] == "source:extra"
        assert error["message"] == "Source 'extra' has changed. Ask Composer to reconnect the file to 'extra', then review the rows."
        await _turn(s, "Reconnect the file to 'extra'.", (tool, args))
        await _approve(s, CHANGED)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_read_can_be_retried_without_replacing_the_source(tmp_path, monkeypatch, execution_fixture, interrupted):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        blob, _ = await _start(s)

        async def busy(blob_id, **kwargs):
            assert blob_id == UUID(blob)
            if interrupted:
                raise RunBridgeUnsettledError("gave_up", operation="read_blob_content_prefix_verified")
            raise OSError("storage busy")

        with monkeypatch.context() as patch:
            patch.setattr(s.app.state.blob_service, "read_blob_content_prefix_verified", busy)
            result = await s.client.post(f"{s.url}/execute")
            assert result.status_code == 422, result.text
            [error] = result.json()["detail"]["errors"]
            assert error["message"] == "Source 'source' could not be read now. Try again."
        await _ready(s)
        await _run(s, ORIGINAL)


@pytest.mark.asyncio
async def test_admitted_source_keeps_the_bytes_it_started_with(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, upload):
        assert upload
        blob, _ = await _start(s)
        service = s.app.state.session_service
        head = await service.get_current_state(s.session_id)
        path = Path(head.sources["source"]["options"]["path"])
        assert path.is_relative_to(tmp_path) and path.read_bytes() == ORIGINAL.encode()
        execution = s.app.state.execution_service
        worker = execution._run_pipeline

        def start_with_changed_source(*args, **kwargs):
            path.write_bytes(CHANGED.encode())
            return worker(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(execution, "_run_pipeline", start_with_changed_source)
            run_id = await _run(s, ORIGINAL)
        assert path.read_bytes() == CHANGED.encode()
        path.write_bytes(ORIGINAL.encode())
        await _turn(s, "Connect my file.", _connect(upload))
        edited = await _turn(s, "Use different colours in your first file.", ("update_blob", {"blob_id": blob, "content": CHANGED}))
        assert edited[0]["success"], edited
        run = await service.get_run(run_id)
        async with acquire_operation_context(service, s.session_id, SessionOperationKind.EXECUTE) as context:
            restored = await s.app.state.execution_service._restore_admitted_run(
                run, user_id="alice", auth_provider_type=s.app.state.settings.auth_provider, session_operation_context=context
            )
        [retained] = restored.retained_inputs
        assert read_retained_input(retained) == ORIGINAL.encode()
        assert restored.settings.executable_config["sources"]["source"]["options"]["path"] == retained.retained_path


@pytest.mark.asyncio
async def test_fork_and_yaml_rebind_read_the_same_rows(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        original, approved = await _start(s)
        await _turn(s, "Which colours are there?")
        service = s.app.state.session_service
        [point] = [
            m for m in await service.get_messages(s.session_id, limit=None) if m.role == "user" and str(m.composition_state_id) == approved
        ]
        fork = await s.client.post(
            f"{s.url}/fork",
            json={"operation_id": str(uuid4()), "from_message_id": str(point.id), "new_message_content": "Go on here"},
        )
        assert fork.status_code == 201, fork.text
        child = _Session(s.app, s.client, UUID(fork.json()["session_id"]), s.provider)
        head = await service.get_current_state(child.session_id)
        assert head.sources["source"]["options"]["blob_ref"] != original
        await _ready(child)
        exported = await s.client.get(f"{s.url}/state/yaml")
        assert exported.status_code == 200, exported.text
        uploaded = await s.client.post(f"{s.url}/blobs", files={"file": ("same.csv", ORIGINAL.encode(), "text/csv")})
        assert uploaded.status_code == 201
        new_id = uploaded.json()["id"]
        assert new_id != original
        imported = await s.client.post(
            f"{s.url}/state/yaml",
            json={
                "yaml": exported.json()["yaml"],
                "source_blob_ids": {"source": new_id},
                "sink_path_bindings": {"main": {"path": {"folder": "outputs", "relative_path": "result.csv"}}},
            },
        )
        assert imported.status_code == 200, imported.text
        await _ready(s)
        await _run(s, ORIGINAL)


@pytest.mark.asyncio
async def test_uploaded_csv_bind_never_auto_declares_or_requests_file_review(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        await _ready(s)
        uploaded = await s.client.post(f"{s.url}/blobs", files={"file": ("colours.csv", ORIGINAL.encode(), "text/csv")})
        assert uploaded.status_code == 201, uploaded.text
        tool, args = _connect(uploaded.json()["id"])
        args["options"] = {"schema": {"mode": "observed"}}
        step = _pipeline(s.session_id, {})["nodes"][0]
        replies = await _turn(s, "Use my upload.", ("upsert_node", step), (tool, args))
        assert all(reply["success"] for reply in replies), replies
        head = await s.app.state.session_service.get_current_state(s.session_id)
        options = head.sources["source"]["options"]
        assert "source_authoring" not in options
        assert options["schema"] == {"mode": "observed"}
        await _ready(s)
        await _run(s, ORIGINAL)


_HEADER = "colour,size\n"
_TEN = [f"colour{n},{n}\n" for n in range(1, 11)]
_PASTED = _HEADER + "".join(_TEN)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("written", "modality"),
    [
        pytest.param(_PASTED, "verbatim", id="all-ten"),
        pytest.param(_HEADER + "".join(_TEN[:6]), "verbatim", id="first-six"),
        pytest.param(_HEADER + "".join(_TEN[:4] + _TEN[5:]), "llm_generated", id="omitted-middle"),
        pytest.param(_PASTED.replace("colour3,3", "colour3,4"), "llm_generated", id="changed-value"),
    ],
)
async def test_model_saved_rows_need_approval(tmp_path, monkeypatch, execution_fixture, written, modality):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        await _ready(s)
        replies = await _turn(s, "Use these ten rows:\n" + _PASTED, _create(written), "connect new")
        assert replies[1]["success"], replies
        with s.app.state.session_engine.connect() as conn:
            blob = conn.execute(select(blobs_table).where(blobs_table.c.id == replies[0]["data"]["blob_id"])).one()
        assert (blob.created_by, blob.creation_modality) == ("assistant", modality)
        head = await s.app.state.session_service.get_current_state(s.session_id)
        authoring = head.sources["source"]["options"]["source_authoring"]
        assert authoring["modality"] == ("disambiguated" if modality == "verbatim" else modality)
        assert authoring["content_hash"] == blob.content_hash
        assert (await s.client.post(f"{s.url}/execute")).status_code == 422
        await _approve(s, written)
        await _run(s, written)


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_file", [False, True], ids=["unchanged-binding", "changed-file"])
async def test_source_file_is_reviewed_before_its_first_run(tmp_path, monkeypatch, execution_fixture, replace_file):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, upload):
        assert upload
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        await _ready(s)
        replies = await _turn(s, "Use these rows exactly:\n" + ORIGINAL, _create(ORIGINAL), "connect new")
        assert replies[1]["success"]
        blob = replies[0]["data"]["blob_id"]
        await _approve(s, ORIGINAL)
        # A binding with no review still runs until its file is replaced.
        service = s.app.state.session_service
        document = state_from_record(await service.get_current_state(s.session_id)).to_dict()
        source = document["sources"]["source"]
        source["options"] = strip_authoring_options(source["options"])
        async with acquire_operation_context(service, s.session_id, SessionOperationKind.COMPOSE) as context:
            await service.save_composition_state(
                s.session_id,
                CompositionStateData(
                    sources=document["sources"],
                    nodes=document["nodes"],
                    edges=document["edges"],
                    outputs=document["outputs"],
                    metadata_=document["metadata"],
                    is_valid=True,
                ),
                provenance="tool_call",
                session_operation_context=context,
            )
        await _ready(s)
        if not replace_file:
            await _run(s, ORIGINAL)
            return
        reviewed_version = await _head(s)
        assert (await _turn(s, "Use my upload instead.", _connect(upload)))[0]["success"]
        changed = await _turn(s, "Replace the unused file.", ("update_blob", {"blob_id": blob, "content": CHANGED}))
        assert changed[0]["success"]
        restored = await s.client.post(
            f"{s.url}/state/revert",
            json={"operation_id": str(uuid4()), "state_id": reviewed_version},
        )
        assert restored.status_code == 200, restored.text

        executed = await s.client.post(f"{s.url}/execute")
        assert executed.status_code == 422, executed.text
        [error] = executed.json()["detail"]["errors"]
        assert error["error_code"] == "source_file_review_required"
        assert error["message"] == ("Source 'source' needs review. Ask Composer to connect its file to 'source', then review the rows.")
        assert await s.cards() == []

        rebound = await _turn(s, "Connect the file to 'source', then review the rows.", _connect(blob))
        assert rebound[0]["success"]
        await _approve(s, CHANGED)
        await _run(s, CHANGED)


@pytest.mark.asyncio
async def test_a_source_path_is_connected_before_its_first_run(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, upload):
        assert upload
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        await _ready(s)
        service = s.app.state.session_service
        document = state_from_record(await service.get_current_state(s.session_id)).to_dict()
        options = document["sources"]["source"]["options"]
        rows = Path(options["path"]).read_text()
        del options["blob_ref"]
        assert options.pop("mode") == "bind_source"
        async with acquire_operation_context(service, s.session_id, SessionOperationKind.COMPOSE) as context:
            await service.save_composition_state(
                s.session_id,
                CompositionStateData(
                    sources=document["sources"],
                    nodes=document["nodes"],
                    edges=document["edges"],
                    outputs=document["outputs"],
                    metadata_=document["metadata"],
                    is_valid=False,
                ),
                provenance="tool_call",
                session_operation_context=context,
            )

        executed = await s.client.post(f"{s.url}/execute")
        assert executed.status_code == 422, executed.text
        [error] = executed.json()["detail"]["errors"]
        assert error["error_code"] == "source_file_review_required"
        assert error["message"] == (
            "Source 'source' needs review. Ask Composer to connect its file to 'source', then review the rows. "
            "If the file is not in this session's files, upload it first."
        )
        assert error["suggestion"] == "Connect the file, then review the rows."

        assert (await _turn(s, "Connect the file, then review the rows.", _connect(upload)))[0]["success"]
        await _ready(s)
        await _run(s, rows)


@pytest.mark.asyncio
async def test_a_missing_upload_is_connected_again_before_run(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, upload):
        assert upload
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        await _ready(s)
        deleted = await s.client.delete(f"{s.url}/blobs/{upload}")
        assert deleted.status_code == 204, deleted.text

        executed = await s.client.post(f"{s.url}/execute")
        assert executed.status_code == 422, executed.text
        [error] = executed.json()["detail"]["errors"]
        assert error["error_code"] == "source_blob_unavailable"
        assert error["message"] == "Source 'source' is missing its file. Upload it again, then ask Composer to connect it to 'source'."

        uploaded = await s.client.post(f"{s.url}/blobs", files={"file": ("rows.csv", ORIGINAL.encode(), "text/csv")})
        assert uploaded.status_code == 201, uploaded.text
        assert (await _turn(s, "Connect the uploaded file to 'source'.", _connect(uploaded.json()["id"])))[0]["success"]
        await _ready(s)
        await _run(s, ORIGINAL)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "way",
    ["set_source_absolute", "set_source_relative", "set_pipeline"],
    ids=["set-source-absolute", "set-source-relative", "set-pipeline"],
)
async def test_source_file_uses_the_reviewable_binding(tmp_path, monkeypatch, execution_fixture, way):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        await _ready(s)
        [created, *_] = await _turn(s, "Make a source file.", _create(CHANGED))
        blob = created["data"]["blob_id"]
        absolute = tmp_path / "blobs" / str(s.session_id) / f"{blob}_colours.csv"
        path = str(absolute if way != "set_source_relative" else absolute.relative_to(tmp_path))
        source = {
            "plugin": "csv",
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {
                "path": path,
                "schema": {"mode": "fixed", "fields": ["colour: str", "size: str"]},
            },
        }
        call: Call = ("set_pipeline", {"pipeline": _pipeline(s.session_id, source)}) if way == "set_pipeline" else ("set_source", source)
        [refused, *_] = await _turn(s, "Use that source file.", call)
        assert not refused["success"]
        [error] = refused["validation"]["errors"]
        assert error["error_code"] == "source_path_policy_invalid"
        assert "set_source_from_blob" in error["message"]
        assert "upload" in error["message"].lower()
        assert await s.cards() == []

        rebound = await _turn(s, "Use set_source_from_blob for that file.", _connect(blob))
        assert rebound[0]["success"]
        await _approve(s, CHANGED)
        await _run(s, CHANGED)


@pytest.mark.asyncio
async def test_a_second_upload_joins_the_pipeline_in_the_next_request(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        await _ready(s)
        uploaded = await s.client.post(f"{s.url}/blobs", files={"file": ("more.csv", CHANGED.encode(), "text/csv")})
        assert uploaded.status_code == 201, uploaded.text
        name, arguments = _connect(uploaded.json()["id"])
        answers = await _turn(
            s,
            "Add the second file.",
            (name, {**arguments, "source_name": "more"}),
            ("upsert_node", {"id": "rows", "node_type": "queue", "input": "rows"}),
        )
        assert [answer["success"] for answer in answers[:2]] == [True, True], answers
        await _ready(s)
        await _run(s, "colour,size\nred,large\nblue,small\nyellow,large\n")


@pytest.mark.asyncio
async def test_a_finished_output_can_be_used_as_the_next_source(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        await _start(s)
        relative_output = f"blobs/{s.session_id}/first-result.csv"
        [patched, *_] = await _turn(
            s,
            "Write this result into my session files.",
            ("patch_output_options", {"sink_name": "main", "patch": {"path": relative_output}}),
        )
        assert patched["success"], patched
        before = await s.client.get(f"{s.url}/blobs")
        assert before.status_code == 200, before.text
        await _ready(s)
        await _run(s, ORIGINAL, relative_output=relative_output)
        engine = s.app.state.session_service._engine
        async with asyncio.timeout(60):
            while True:
                with engine.connect() as connection:
                    released_at = connection.execute(
                        select(session_operation_fences_table.c.released_at).where(
                            session_operation_fences_table.c.session_id == str(s.session_id)
                        )
                    ).scalar_one()
                if released_at is not None:
                    break
                await asyncio.sleep(0.02)
        after = await s.client.get(f"{s.url}/blobs")
        assert after.status_code == 200, after.text
        assert [item["id"] for item in after.json()] == [item["id"] for item in before.json()]

        source = _connect("")[1]
        del source["blob_id"]
        source.update(plugin="csv")
        source["options"]["path"] = relative_output
        [refused, *_] = await _turn(s, "Use that finished file as the next source.", ("set_source", source))
        assert not refused["success"]
        [error] = refused["validation"]["errors"]
        assert error["error_code"] == "source_path_policy_invalid"
        assert error["message"] == (
            "Source file path options (path or file) cannot be used in Composer. Use set_source_from_blob; "
            "upload the file first if it is not already in this session's files."
        )

        output = tmp_path / relative_output
        uploaded = await s.client.post(f"{s.url}/blobs", files={"file": (output.name, output.read_bytes(), "text/csv")})
        assert uploaded.status_code == 201, uploaded.text
        answers = await _turn(
            s,
            "Connect the uploaded file, then use the normal output.",
            _connect(uploaded.json()["id"]),
            ("patch_output_options", {"sink_name": "main", "patch": {"path": f"outputs/{s.session_id}/result.csv"}}),
        )
        assert all(answer["success"] for answer in answers), answers
        await _ready(s)
        await _run(s, ORIGINAL)


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["create_blob", "update_blob", "inline_blob"])
async def test_whole_source_at_tool_limit(tmp_path, monkeypatch, execution_fixture, writer):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        service = s.app.state.execution_service
        service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        reads = []
        read = service._blob_service.read_blob_content_prefix_verified

        async def observe(*args, **kwargs):
            prefix, digest, size = await read(*args, **kwargs)
            reads.append((len(prefix), digest, size))
            return prefix, digest, size

        def colours(chars):
            width, extra = divmod(chars, 20)
            return "colour,size\n" + "".join("x" * (width + (index < extra)) + ",large\n" for index in range(20))

        sample = colours(0)
        if writer == "inline_blob":
            rows = colours(262_144 - len(sample))
            assert len(rows) == 262_144
            source = _connect("")[1]
            del source["blob_id"]
            source.update(plugin="csv", inline_blob=_create(rows)[1])
            calls = [("set_pipeline", {"pipeline": _pipeline(s.session_id, source)})]
        else:
            if writer == "update_blob":
                [first, *_] = await _turn(s, "Make a file.", _create(ORIGINAL))
                args = {"blob_id": first["data"]["blob_id"], "content": sample}
            else:
                args = _create(sample)[1]
            rows = colours(JSON_MAX_TOTAL_UTF8_BYTES - len(json.dumps(args)))
            args["content"] = rows
            assert len(json.dumps(args).encode()) == JSON_MAX_TOTAL_UTF8_BYTES
            calls = [(writer, args), "connect new"]
        answers = await _turn(s, "Make a long colour name and use this file.", *calls)
        assert all(answer["success"] for answer in answers), str(answers)[:700]
        monkeypatch.setattr(service._blob_service, "read_blob_content_prefix_verified", observe)
        await _approve(s, rows)
        assert reads == [(8192, hashlib.sha256(rows.encode()).hexdigest(), len(rows))]
        await _run(s, rows)
