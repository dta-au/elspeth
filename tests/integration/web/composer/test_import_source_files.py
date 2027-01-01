"""Session YAML import rebinds the actual files before asking for approval."""

import pytest
import yaml

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.freeze import deep_thaw
from tests.helpers import execution_custody
from tests.helpers.session_fences import acquire_compose_context
from tests.integration.web.composer.test_approved_source_file import _approve, _create, _ready, _run, _turn
from tests.integration.web.composer.test_review_card_text import _approve_and_run
from tests.integration.web.composer.test_several_source_files import _CUT, _FULL, _SECOND, _bind_files, _blocked, _draft, _save_pair
from tests.integration.web.composer.test_source_questions_survive_model_rewrites import _session

execution_fixture = execution_custody.execution_fixture


async def _upload(s, name, content):
    response = await s.client.post(f"{s.url}/blobs", files={"file": (name, content.encode(), "text/csv")})
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _export(s):
    exported = await s.client.get(f"{s.url}/state/yaml")
    assert exported.status_code == 200, exported.text
    return {"yaml": exported.json()["yaml"], "sink_path_bindings": {"main": {"path": {"folder": "outputs", "relative_path": "result.csv"}}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("plural", [False, True])
async def test_import_refuses_unreadable_review_file(tmp_path, monkeypatch, execution_fixture, plural):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        if plural:
            ids = await _save_pair(s)
            await _turn(s, "Use both.", _bind_files(ids))
            await _approve(s, _draft())
        else:
            await s.answer_source_card()
        body = await _export(s)
        service = s.app.state.session_service
        before = await service.get_current_state(s.session_id)
        async with acquire_compose_context(service, s.session_id) as context:
            record = await s.app.state.blob_service.create_blob(
                s.session_id,
                "saved.csv",
                b"\xff\xfec\x00",
                "text/csv",
                created_by="assistant",
                session_operation_context=context,
                origin=UserRequest(),
            )
        if plural:
            body["source_blob_rows"] = {"source": {"blob_ids": [ids[0], str(record.id)]}}
        else:
            body["source_blob_ids"] = {"source": str(record.id)}
        response = await s.client.post(f"{s.url}/state/yaml", json=body)
        assert response.status_code == 400, response.text
        assert response.json()["detail"] == f"Blob '{record.id}' is not valid UTF-8 text (invalid start byte at byte offset 0)."
        assert (await service.get_current_state(s.session_id)).id == before.id
        assert await s.cards() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["pasted", "generated", "uploaded"])
async def test_import_single_source_file(tmp_path, monkeypatch, execution_fixture, origin):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        request = "Invent six rows." if origin == "generated" else "Use these rows.\n" + _FULL
        made, bound = await _turn(s, request, _create(_CUT), "connect new")
        assert bound["success"]
        await _approve(s, _CUT)
        body = await _export(s)
        blob = await _upload(s, "mine.csv", _CUT) if origin == "uploaded" else made["data"]["blob_id"]
        body["source_blob_ids"] = {"source": blob}
        imported = await s.client.post(f"{s.url}/state/yaml", json=body)
        assert imported.status_code == 200, imported.text
        if origin != "uploaded":
            [card] = await s.cards()
            assert card["source_summary"] == "colours.csv: 6 rows"
            await _blocked(s)
            await _approve(s, _CUT)
        await _ready(s)
        await _run(s, _CUT)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["pasted", "generated", "uploaded", "mixed", "embedded", "mismatch"])
async def test_import_ordered_source_files(tmp_path, monkeypatch, execution_fixture, origin):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        first = _CUT.replace("colour3,3", "colour3,4") if origin == "generated" else _CUT
        ids = await _save_pair(s, first)
        await _turn(s, "Use both.", _bind_files(ids))
        await _approve(s, _draft(first))
        body = await _export(s)
        if origin in ("uploaded", "mixed"):
            ids[1] = await _upload(s, "mine.csv", _SECOND)
            if origin == "uploaded":
                ids[0] = await _upload(s, "also-mine.csv", first)
        if origin in ("embedded", "mismatch"):
            head = await s.app.state.session_service.get_current_state(s.session_id)
            entries = deep_thaw(head.sources["source"]["options"]["blobs"])
            if origin == "mismatch":
                entries[0]["size_bytes"] += 1
            document = yaml.safe_load(body["yaml"])
            document["sources"]["source"]["options"]["blobs"] = entries
            body["yaml"] = yaml.safe_dump(document)
        else:
            body["source_blob_rows"] = {"source": {"blob_ids": ids}}
        imported = await s.client.post(f"{s.url}/state/yaml", json=body)
        if origin == "mismatch":
            assert imported.status_code == 400, imported.text
            assert imported.json()["detail"] == "The file list does not match the session files."
            assert (await s.app.state.session_service.get_current_state(s.session_id)).id == head.id
            return
        assert imported.status_code == 200, imported.text
        if origin == "uploaded":
            await _ready(s)
            return
        [card] = await s.cards()
        assert card["kind"] == "invented_source"
        await _blocked(s)
        expected = (
            f"first.csv: 7 lines with content, header included if there is one\n\n--- first.csv ---\n{first}"
            if origin == "mixed"
            else _draft(first)
        )
        output = await _approve_and_run(s, card, expected)
        assert len(output) == 8
        assert [row["colour"] for row in output] == [f"colour{n}" for n in range(1, 7)] + ["violet", "yellow"]
