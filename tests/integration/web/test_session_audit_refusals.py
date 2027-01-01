"""A user action and damage to stored evidence have distinct outcomes."""

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from elspeth.web.composer.service import ComposerAvailability, ComposerServiceImpl
from elspeth.web.landscape_access import open_landscape_db
from elspeth.web.sessions.models import blobs_table, chat_messages_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.helpers.composer_operations import build_composer_operation_app, message_body, submit_and_settle
from tests.helpers.session_fences import acquire_compose_context
from tests.integration.web.composer.test_freeform_pipeline_planner import _Choice, _Message, _Response
from tests.integration.web.composer.test_freeform_proposal_prevalidation import _inline_pipeline_args
from tests.unit.web.composer.conftest import _make_settings
from tests.unit.web.composer.test_pipeline_planner import _response_with_call_id

pytestmark = pytest.mark.asyncio


def _fork(message_id: UUID) -> dict[str, str]:
    return {"operation_id": str(uuid4()), "from_message_id": str(message_id), "new_message_content": "Start again"}


@pytest.mark.parametrize("binding", ["source", "prompt"])
@pytest.mark.parametrize("damage", [False, True], ids=["deleted", "damaged"])
async def test_bound_file(tmp_path: Path, binding: str, damage: bool) -> None:
    ws = await build_composer_operation_app(tmp_path)
    service = ws.app.state.session_service
    url = f"/api/sessions/{ws.session_id}"
    async with AsyncClient(
        transport=ASGITransport(app=ws.app), base_url="http://test", headers={"Authorization": f"Bearer {ws.token}"}
    ) as client:
        prompt = binding == "prompt"
        upload = ("classify.txt", b"Classify {{ row.value }}", "text/plain") if prompt else ("sales.csv", b"value\n42\n", "text/csv")
        response = await client.post(f"{url}/blobs", files={"file": upload})
        assert response.status_code == 201, response.text
        (blob,) = await ws.app.state.blob_service.list_blobs(ws.session_id)
        args = _inline_pipeline_args(tmp_path)
        source = args["source"]
        del source["inline_blob"]
        nodes = []
        if prompt:
            source["on_success"] = "rows"
            source["options"]["path"] = str(tmp_path / "blobs" / str(ws.session_id) / "input.csv")
            nodes.append(
                {
                    "id": "classify",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "rows",
                    "on_success": "main",
                    "on_error": "discard",
                    "options": {"prompt_template": {"mode": "inline_content", "blob_ref": str(blob.id), "sha256": blob.content_hash}},
                }
            )
        else:
            source["options"].update(path=blob.storage_path, blob_ref=str(blob.id))
        async with acquire_compose_context(service, ws.session_id) as context:
            saved = await service.save_composition_state(
                ws.session_id,
                CompositionStateData(
                    sources={"sales": source},
                    nodes=nodes,
                    edges=[],
                    outputs=[
                        {
                            "name": "main",
                            "plugin": "json",
                            "on_write_failure": "discard",
                            "options": {
                                "path": str(tmp_path / "outputs" / str(ws.session_id) / "out.jsonl"),
                                "schema": {"mode": "observed"},
                                "format": "jsonl",
                                "mode": "write",
                                "collision_policy": "auto_increment",
                            },
                        }
                    ],
                    metadata_={"name": "Sales", "description": ""},
                    is_valid=True,
                ),
                provenance="session_seed",
                session_operation_context=context,
            )
            if not damage and not prompt:
                original = await service.add_message(
                    ws.session_id,
                    "user",
                    "First fork",
                    composition_state_id=saved.id,
                    writer_principal="route_user_message",
                    session_operation_context=context,
                )
                first_request = _fork(original.id)
        if not damage and not prompt:
            first = await client.post(f"{url}/fork", json=first_request)
            assert first.status_code == 201, first.text
        if damage:
            Path(blob.storage_path).write_bytes(b"x" * blob.size_bytes)
        else:
            deleted = await client.delete(f"{url}/blobs/{blob.id}")
            assert deleted.status_code == 204, deleted.text
            if not prompt:
                replay = await client.post(f"{url}/fork", json=first_request)
                assert replay.status_code == 201 and replay.json() == first.json()
        async with acquire_compose_context(service, ws.session_id) as context:
            for message in ("Describe the pipeline", "Try again"):
                target = await service.add_message(
                    ws.session_id,
                    "user",
                    message,
                    composition_state_id=saved.id,
                    writer_principal="route_user_message",
                    session_operation_context=context,
                )
        fork = await client.post(f"{url}/fork", json=_fork(target.id))
        print(binding, damage, fork.status_code, fork.text)
        if not prompt:
            if damage:
                # Export checks the saved path. Fork also checks the bytes themselves.
                with ws.app.state.session_engine.begin() as conn:
                    conn.execute(
                        update(blobs_table).where(blobs_table.c.id == str(blob.id)).values(storage_path=str(tmp_path / "wrong.csv"))
                    )
            export = await client.get(f"{url}/state/yaml")
            print("export", damage, export.status_code, export.text)
            if damage:
                assert export.status_code == 500 and export.json()["error_type"] == "audit_integrity_error"
                assert export.json()["detail"] == "ELSPETH stopped before replying because it could not verify this session's audit trail."
            else:
                assert export.status_code == 409 and "sales" in export.json()["detail"] and "upload" in export.text.lower()
        if damage:
            assert fork.status_code == 500 and "could not verify its audit evidence" in fork.text
        else:
            assert fork.status_code == 409, fork.text
            assert ("classify" if prompt else "sales") in fork.json()["detail"]
            assert str(blob.id) in fork.text and "earlier" in fork.text


@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize(
    "data",
    ["a,b,c\nAda,2,3\n".encode("utf-16"), b"a,b,c\n" + b"a,2,3\n" * 1500 + b"\xe9,1,2\n", b"a,b,c\nAda,2,3\n"],
    ids=["excel", "late", "utf8"],
)
async def test_header_only_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: bool, data: bytes) -> None:
    ws = await build_composer_operation_app(tmp_path)
    app = ws.app
    service = app.state.session_service
    settings = _make_settings(tmp_path, composer_model="test/planner", composer_boot_probe_enabled=False)
    monkeypatch.setattr(
        "elspeth.web.composer.service.compute_availability",
        lambda **kw: ComposerAvailability(available=True, provider="test", model=settings.composer_model),
    )
    composer = ComposerServiceImpl.for_trained_operator(
        app.state.catalog_service, settings, sessions_service=service, session_engine=app.state.session_engine
    )
    app.state.composer_service = composer
    await service.update_composer_preferences(ws.session_id, trust_mode="auto_commit", density_default="high", actor="test")
    url = f"/api/sessions/{ws.session_id}"
    args = _inline_pipeline_args(tmp_path)
    args["source"]["inline_blob"]["content"] = "name,email\n"
    args["outputs"][0]["options"]["path"] = str(tmp_path / "outputs" / str(ws.session_id) / "out.jsonl")
    state_id = None
    if edit:
        async with acquire_compose_context(service, ws.session_id) as context:
            state = await service.save_composition_state(
                ws.session_id,
                CompositionStateData(
                    sources={
                        "source": {
                            "plugin": "csv",
                            "on_success": "main",
                            "on_validation_failure": "discard",
                            "options": {"schema": {"mode": "observed"}},
                        }
                    },
                    metadata_={"name": "Draft", "description": ""},
                    is_valid=False,
                ),
                provenance="session_seed",
                session_operation_context=context,
            )
            state_id = state.id
    replies = iter([_response_with_call_id("table", "set_pipeline" if edit else "emit_pipeline_proposal", {"pipeline": args})])

    async def completion(**kwargs):
        if "response_format" in kwargs:
            content = json.dumps(
                {"verdict": "CLEAN", "category": "other", "steps": [], "findings": "", "note": None, "publication_verdict": "ADMIT"}
            )
        elif (reply := next(replies, None)) is not None:
            return reply
        else:
            content = "The empty table is ready."
        return _Response(
            choices=[_Choice(message=_Message(content=content, tool_calls=[]))],
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.01},
            model=kwargs["model"],
        )

    monkeypatch.setattr("litellm.acompletion", completion)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": f"Bearer {ws.token}"}
    ) as client:
        upload = await client.post(f"{url}/blobs", files={"file": ("other.csv", data, "text/csv")})
        assert upload.status_code == 201, upload.text
        assert upload.json()["mime_type"] == "text/csv"
        with open_landscape_db(app.state.settings) as db, monkeypatch.context() as scoped:
            scoped.setattr(app.state, "secret_landscape_db", db)
            turn = await submit_and_settle(
                client,
                app,
                path=f"{url}/messages",
                body=message_body("Build an empty table with CSV header name,email\n", state_id=state_id),
            )
        print("turn", edit, turn.final.json()["status"], turn.final.json()["error"])
        turn.result()
        proposals = (await client.get(f"{url}/proposals", params={"status": "pending"})).json()
        if edit:
            assert proposals == []
        else:
            # A first pipeline over a file the model saved waits for the person, also with auto-save on.
            assert await service.get_current_state(ws.session_id) is None
            (proposal,) = proposals
            accepted = await client.post(
                f"{url}/proposals/{proposal['id']}/accept", json={"draft_hash": proposal["pipeline_metadata"]["draft_hash"]}
            )
            assert accepted.status_code == 200, accepted.text
            assert accepted.json()["status"] == "committed"
        saved = await service.get_current_state(ws.session_id)
        assert saved is not None
        ref = saved.sources["source"]["options"]["blob_ref"]
        assert ref != upload.json()["id"]
        (card,) = (await client.get(f"{url}/interpretations", params={"status": "pending"})).json()["events"]
        assert card["kind"] == "invented_source" and "name,email" in card["llm_draft"]
        content = await client.get(f"{url}/blobs/{ref}/content")
        assert content.status_code == 200 and content.text == "name,email\n"


@pytest.mark.parametrize("before", [True, False])
async def test_fork_around_damaged_assistant(tmp_path: Path, before: bool) -> None:
    ws = await build_composer_operation_app(tmp_path)
    service = ws.app.state.session_service
    async with acquire_compose_context(service, ws.session_id) as context:

        async def user(text: str):
            return await service.add_message(
                ws.session_id, "user", text, writer_principal="route_user_message", session_operation_context=context
            )

        await user("Keep this")
        early = await user("Replace this")
        damaged = await service.add_message(
            ws.session_id, "assistant", "Saved answer", writer_principal="compose_loop", session_operation_context=context
        )
        late = await user("Too late")
    with ws.app.state.session_engine.begin() as conn:
        conn.execute(update(chat_messages_table).where(chat_messages_table.c.id == str(damaged.id)).values(tool_calls=[{}]))
    url = f"/api/sessions/{ws.session_id}"
    async with AsyncClient(
        transport=ASGITransport(app=ws.app), base_url="http://test", headers={"Authorization": f"Bearer {ws.token}"}
    ) as client:
        response = await client.post(f"{url}/fork", json=_fork(early.id if before else late.id))
        print("fork", before, response.status_code, response.text)
        listed = await client.get(f"{url}/messages")
        assert listed.status_code == 200 and listed.headers["X-Elspeth-Tool-Results-Unavailable"] == "1" and "Saved answer" in listed.text
        if before:
            assert response.status_code == 201, response.text
            copied = await service.get_messages(UUID(response.json()["session_id"]))
            assert [row.content for row in copied if row.role != "audit"] == [
                "Keep this",
                "Conversation forked from an earlier point.",
                "Start again",
            ]
        else:
            assert response.status_code == 500 and response.json()["error_type"] == "audit_integrity_error"
            assert (
                response.json()["detail"]
                == "A saved reply is damaged. Fork from an earlier user message before that reply, or start a new session."
            )
