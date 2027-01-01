"""A review accepts the displayed draft verbatim and leaves the pipeline runnable."""

import asyncio
import csv
import io
import json
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import null, update

from elspeth.web.interpretation_state import GATE_CONDITION_AUTHORED_USER_TERM
from elspeth.web.sessions.models import composition_states_table
from tests.helpers import execution_custody
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.web.composer.test_approved_source_file import _connect, _create, _head, _ready, _turn
from tests.integration.web.composer.test_source_questions_survive_model_rewrites import _ROWS, _pipeline, _session
from tests.unit.web.sessions import test_routes

execution_fixture = execution_custody.execution_fixture
_PEOPLE = [
    {"colour": "red", "size": "1", "address": {"city": "Perth"}},
    {"colour": "blue", "size": "2", "address": {"city": "Hobart"}},
]
_RECORDS = [json.dumps(person) for person in _PEOPLE]
_COMPACT = json.dumps(_PEOPLE)
_PER_LINE = "[\n" + ",\n".join(_RECORDS) + "\n]"
_JSONL = "\n".join(_RECORDS) + "\n"


async def _mode(s, mode):
    response = await s.client.patch(f"{s.url}/composer/preferences", json={"trust_mode": mode, "density_default": "high"})
    assert response.status_code == 200, response.text


async def _accept_proposals(s):
    response = await s.client.get(f"{s.url}/proposals", params={"status": "pending"})
    assert response.status_code == 200, response.text
    for proposal in response.json():
        body = {"draft_hash": proposal["pipeline_metadata"]["draft_hash"]} if proposal.get("pipeline_metadata") else {}
        accepted = await s.client.post(f"{s.url}/proposals/{proposal['id']}/accept", json=body)
        assert accepted.status_code == 200, accepted.text


async def _approve_and_run(s, card, draft):
    assert card["llm_draft"] == draft
    response = await s.client.post(f"{s.url}/interpretations/{card['id']}/resolve", json={"choice": "accepted_as_drafted"})
    assert response.status_code == 200, response.text
    assert response.json()["event"]["accepted_value"] == draft
    await _ready(s)
    started = await s.client.post(f"{s.url}/execute")
    assert started.status_code == 202, started.text
    run_id = UUID(started.json()["run_id"])
    async with asyncio.timeout(60):
        while (run := await s.app.state.session_service.get_run(run_id)).status in {"running", "pending", "queued"}:
            await asyncio.sleep(0.02)
    assert run.status == "completed", run
    output = Path(s.app.state.settings.data_dir) / "outputs" / str(s.session_id) / "result.csv"
    with output.open(newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize(
    ("mime", "extension", "rows"),
    [
        ("text/csv", "csv", "colour,size\nred,1\nblue,2\n"),
        ("text/csv", "csv", "colour,size\nHello {{ name }},1\nblue,2\n"),
        ("text/csv", "csv", 'colour,size\n"{""a"":{""b"":1}}",1\nblue,2\n'),
        ("text/csv", "csv", "colour,size\nred\tdark,1\nblue,2\n"),
        ("text/csv", "csv", "colour,size,city\nred,1,Per\fth\nblue,2,Hobart\n"),
        ("text/csv", "csv", "colour,size,city\nred,1,Per\x1bth\nblue,2,Hobart\n"),
        ("application/json", "json", _COMPACT),
        ("application/json", "json", _PER_LINE),
        ("application/json", "json", json.dumps(_PEOPLE, indent=2)),
        ("application/x-jsonlines", "jsonl", _JSONL),
    ],
    ids=["plain", "braces", "json-cell", "tab", "form-feed", "escape", "compact", "one-per-line", "indented", "json-lines"],
)
async def test_source_card_text(tmp_path, monkeypatch, execution_fixture, mode, mime, extension, rows):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        await _ready(s)
        create = ("create_blob", {"filename": f"people.{extension}", "mime_type": mime, "content": rows})
        made = (await _turn(s, "Invent two people.", create))[0]
        assert made["success"], made
        await _mode(s, mode)
        name, args = _connect(made["data"]["blob_id"])
        args["options"]["schema"]["mode"] = "flexible"
        if extension != "csv":
            args["options"]["format"] = extension
        await _turn(s, "Connect it.", (name, args))
        await _accept_proposals(s)
        [card] = await s.cards()
        assert card["kind"] == "invented_source"
        result = await _approve_and_run(s, card, rows)
        if extension == "csv":
            assert result == list(csv.DictReader(io.StringIO(rows, newline="")))
        else:
            assert [(row["colour"], row["size"]) for row in result] == [("red", "1"), ("blue", "2")]


@pytest.mark.asyncio
async def test_source_card_requires_a_readable_head(tmp_path, monkeypatch, execution_fixture):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        await s.answer_source_card()
        await _turn(s, "Invent rows.", _create("colour,size\ngreen,small\n"), "connect new")
        [card] = await s.cards()
        assert card["kind"] == "invented_source"
        head = await _head(s)
        with s.app.state.session_engine.begin() as connection:
            connection.execute(update(composition_states_table).where(composition_states_table.c.id == head).values(metadata_=null()))
        response = await s.client.get(f"{s.url}/interpretations", params={"status": "pending"})
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["error_type"] == "composition_state_unavailable" and detail["state_id"] == head


def _gate(reason):
    gate = {
        "id": "g",
        "node_type": "gate",
        "input": "passed",
        "condition": "row['colour'] != 'none'",
        "routes": {"true": "main", "false": "discard"},
        "on_error": "discard",
    }
    if reason is not None:
        row = {"kind": "pipeline_decision", "user_term": GATE_CONDITION_AUTHORED_USER_TERM, "draft": reason}
        gate["options"] = {"interpretation_requirements": [row]}
    return "upsert_node", gate


async def _prepare_gate(s):
    step = _pipeline(s.session_id, {})["nodes"][0]
    step["on_success"] = "passed"
    reply = (await _turn(s, "Prepare a check.", ("upsert_node", step)))[0]
    assert reply["success"], reply


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize(
    ("reason", "followup"),
    [
        pytest.param("Plain text", None, id="plain"),
        pytest.param("Keep {{ colour }}.", None, id="braces"),
        pytest.param(_COMPACT, None, id="compact"),
        pytest.param(_PER_LINE, None, id="one-per-line"),
        pytest.param(_JSONL, None, id="json-lines"),
        pytest.param("Keep red\fand blue.", None, id="form-feed"),
        pytest.param("Keep red\x1band blue.", None, id="escape"),
        pytest.param(_RECORDS[0], "request", id="different-review-words"),
        pytest.param(_RECORDS[0], "rewrite", id="step-without-reason"),
    ],
)
async def test_decision_card_text(tmp_path, monkeypatch, execution_fixture, mode, reason, followup):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        await _ready(s)
        await _prepare_gate(s)
        await _mode(s, mode)
        await _turn(s, "Let only coloured rows pass.", _gate(reason))
        await _accept_proposals(s)
        [card] = await s.cards()
        assert card["kind"] == "pipeline_decision"
        if followup == "request":
            request = {
                "affected_node_id": "g",
                "kind": card["kind"],
                "user_term": card["user_term"],
                "llm_draft": "Rows with any colour pass.",
            }
            reply = (await _turn(s, "Reword the reason.", ("request_interpretation_review", request)))[0]
            assert not reply["success"] and reply["error_code"] == "semantic_rule"
        elif followup == "rewrite":
            reply = (await _turn(s, "Repeat the step.", _gate(None)))[0]
            assert reply["success"], reply
            await _accept_proposals(s)
        [current] = await s.cards()
        assert current["id"] == card["id"]
        assert await _approve_and_run(s, card, reason) == list(csv.DictReader(io.StringIO(_ROWS.decode())))


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.testcontainer)])
def store(request, monkeypatch):
    if request.param == "sqlite":
        yield request.param
    else:
        with postgres_test_target(driver="psycopg") as url:
            create_engine = test_routes.create_session_engine
            monkeypatch.setattr(test_routes, "create_session_engine", lambda _url: create_engine(url))
            yield request.param


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["file", "inline", "inline_late", "decision"])
async def test_nul_refused_before_review(tmp_path, monkeypatch, execution_fixture, store, origin):
    async with _session(tmp_path, monkeypatch, execution_fixture, writer="set_source_from_blob") as (s, _):
        assert s.app.state.session_engine.dialect.name == store
        s.app.state.execution_service._blob_service = s.app.state.blob_service
        await s.answer_source_card()
        await _ready(s)
        create = _create("colour,size\nred\x00dark,1\n")
        if origin == "decision":
            await _prepare_gate(s)
            call = _gate("Choose\x00red.")
        elif origin == "file":
            made = (await _turn(s, "Invent rows.", create))[0]
            assert made["success"], made
            call = _connect(made["data"]["blob_id"])
        else:
            source = _connect("")[1]
            del source["blob_id"]
            if origin == "inline_late":
                create = _create("colour,size\nblue,2\nred\x00dark,1\n")
            source.update(plugin="csv", inline_blob=create[1])
            call = ("set_pipeline", {"pipeline": _pipeline(s.session_id, source)})
        before = await _head(s)
        reply = (await _turn(s, "Use it.", call))[0]
        assert not reply["success"], reply
        if origin in ("decision", "inline_late"):
            error = reply["validation"]["errors"][0]
            assert error["error_code"] == "interpretation_requirements_invalid"
            assert "Remove NUL" in error["message"]
        elif origin == "inline":
            error = reply["validation"]["errors"][0]
            assert error["error_code"] == "inline_source_csv_inspection_failed"
            assert "without NUL" in reply["validation_guidance"]["codes"][error["error_code"]]["suggested_fix"]
        else:
            assert reply["error_code"] == "semantic_rule"
            assert "without NUL" in reply["error"]
        assert await _head(s) == before
        assert await s.cards() == []
