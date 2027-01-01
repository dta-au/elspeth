"""Only a verified proposal supplies the draft for an empty-state revision."""

import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.pipeline_planner import _planner_request_size
from elspeth.web.composer.pipeline_proposal import AbsentBase, PresentBase, composition_content_hash
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import composition_proposals_table
from tests.integration.web.composer._planner_session import MODES, accept, begin, emit, listing, request, text, world


def revise(messages):
    raw = request(messages)
    if "proposal_context" not in raw:
        return text("Which pipeline do you mean?")
    assert raw["intent"] == "Make the threshold 650"
    draft = raw["proposal_context"]["waiting"]["pipeline"]
    [gate] = [node for node in draft["nodes"] if node["id"] == "split"]
    gate["condition"] = "row['amount'] > 650"
    return emit(draft)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", MODES)
async def test_follow_up_needs_first_draft(tmp_path, monkeypatch, mode):
    async with world(tmp_path, monkeypatch, mode) as s:
        old, blob = await begin(s, extra=9000)
        assert "proposal_context" not in request(s.prov.seen[0][0])
        service = s.app.state.session_service
        authority = await service.get_authoritative_pipeline_proposal(session_id=UUID(s.sid), proposal_id=UUID(old["id"]))
        expected = deep_thaw(authority.proposal.pipeline)
        second = await s.send("Make the threshold 650", revise)
        assert len(s.prov.seen) == 1
        raw = request(s.prov.seen[0][0])
        assert raw["current_state"]["nodes"] == [] and await s.head() is None
        assert "proposal_context" in raw
        waiting = raw["proposal_context"]["waiting"]
        assert waiting["id"] == old["id"] and waiting["status"] == "proposed, not applied"
        assert waiting["pipeline"] == expected
        assert waiting["pipeline"]["source"]["blob_id"] == blob
        assert waiting["declared_order"] == old["declared_order"]
        assert second.st == "completed"
        if mode == "auto_commit":
            [new] = [p for p in await listing(s) if p["id"] != old["id"]]
            result = await service.get_authoritative_pipeline_proposal(session_id=UUID(s.sid), proposal_id=UUID(new["id"]))
            expected["nodes"][1]["condition"] = "row['amount'] > 650"
            assert deep_thaw(result.proposal.pipeline) == expected


@pytest.mark.asyncio
async def test_latest_operator_decision(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        old, _ = await begin(s)
        status, closed = await s.r("POST", f"/proposals/{old['id']}/reject", json={})
        assert status == 200 and closed["status"] == "rejected"
        status, events = await s.r("GET", "/proposal-events")
        assert status == 200
        [end] = [e for e in events if e["proposal_id"] == old["id"] and e["event_type"] == "proposal.rejected"]
        assert end["payload"]["reason_code"] == "operator_rejected"
        second = await s.send("What now?", text("What would you like to change?"))
        assert second.st == "completed" and len(s.prov.seen) == 1
        context = request(s.prov.seen[0][0])["proposal_context"]
        assert "waiting" not in context
        assert context["last_decision"] == {"id": old["id"], "outcome": "rejected"}


@pytest.mark.asyncio
async def test_accepted_decision_has_no_waiting_draft(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        old, _ = await begin(s)
        assert (await accept(s, old))[0] == 200
        service = s.app.state.session_service
        record = await service.get_current_state(UUID(s.sid))
        base = PresentBase(state_id=record.id, composition_content_hash=composition_content_hash(state_from_record(record)))
        context = await service.planner_proposal_context(UUID(s.sid), base)
        assert context == {"last_decision": {"id": old["id"], "outcome": "accepted"}}


@pytest.mark.asyncio
async def test_planner_tracks_published_draft_across_refusal(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch, "auto_commit") as s:
        first, _ = await begin(s)
        assert (await s.send("Make the threshold 650", revise)).st == "completed"
        assert "proposal_context" in request(s.prov.seen[0][0])
        [second] = [p for p in await listing(s) if p["id"] != first["id"]]
        for row, amount in ((second, 650), (first, 500)):
            if row is first:
                status, closed = await s.r("POST", f"/proposals/{second['id']}/reject", json={})
                assert status == 200 and closed["status"] == "rejected"
            result = await s.send("What threshold are you proposing?", text("Would you like to change it?"))
            assert result.st == "completed" and len(s.prov.seen) == 1
            context = request(s.prov.seen[0][0])["proposal_context"]
            waiting = context["waiting"]
            assert waiting["id"] == row["id"]
            assert waiting["pipeline"]["nodes"][1]["condition"] == f"row['amount'] > {amount}"
            if row is first:
                assert context["last_decision"] == {"id": second["id"], "outcome": "rejected"}


@pytest.mark.asyncio
async def test_the_replaced_proposal_changes_nothing_after_the_new_one_is_accepted(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch, "auto_commit") as s:
        old, _ = await begin(s)
        assert (await s.send("Make the threshold 650", revise)).st == "completed"
        [new] = [p for p in await listing(s) if p["id"] != old["id"]]
        assert (await accept(s, new))[0] == 200
        head = await s.head()
        versions = await s.r("GET", "/state/versions")
        assert versions[0] == 200
        assert (await accept(s, old))[0] == 409
        assert await s.head() == head
        assert await s.r("GET", "/state/versions") == versions


@pytest.mark.asyncio
@pytest.mark.parametrize("room", [0, 30000])
async def test_actual_ceiling(tmp_path, monkeypatch, room):
    async with world(tmp_path, monkeypatch) as s:
        old, _ = await begin(s, extra=16000)
        messages, tools = s.prov.seen[0]
        limit = _planner_request_size(messages, tools) + 3000 + room
        owner = s.app.state.composer_service._planning_application
        monkeypatch.setattr(owner, "_settings", owner._settings.model_copy(update={"composer_planner_max_request_bytes": limit}))
        second = await s.send("Make the threshold 650", text("Which file?"))
        assert await listing(s) == [old]
        if room:
            assert len(s.prov.seen) == 1 and second.st == "completed"
            assert request(s.prov.seen[0][0])["proposal_context"]["waiting"]["id"] == old["id"]
        else:
            assert not s.prov.seen
            assert second.st == "failed" and second.body["error"]["error_type"] == "context_budget_exceeded"


@pytest.mark.asyncio
async def test_the_read_waits_for_no_writer(tmp_path, monkeypatch):
    async with world(tmp_path, monkeypatch) as s:
        old, _ = await begin(s)
        engine = s.app.state.session_engine
        assert engine.dialect.name == "sqlite"
        service = s.app.state.session_service
        with engine.begin() as writer:  # Holds BEGIN IMMEDIATE.
            context = await asyncio.wait_for(service.planner_proposal_context(UUID(s.sid), AbsentBase()), timeout=60)
            assert writer.in_transaction()
        assert context["waiting"]["id"] == old["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "refusal"),
    [
        (None, "pending pipeline proposal row authority binding is malformed"),
        ("reject", "rejected pipeline proposal row terminal binding is malformed"),
        ("accept", "committed pipeline proposal terminal event pointer is malformed"),
    ],
)
async def test_a_damaged_lifecycle_never_reaches_the_planner(tmp_path, monkeypatch, decision, refusal):
    async with world(tmp_path, monkeypatch, "explicit_approve") as s:
        old, _ = await begin(s)
        if decision == "reject":
            assert (await s.r("POST", f"/proposals/{old['id']}/reject", json={}))[0] == 200
        elif decision == "accept":
            assert (await accept(s, old))[0] == 200
        service = s.app.state.session_service
        base = AbsentBase()
        assert await service.planner_proposal_context(UUID(s.sid), base)
        with s.app.state.session_engine.begin() as conn:
            row = composition_proposals_table.c
            conn.execute(update(composition_proposals_table).where(row.id == old["id"]).values(audit_event_id=str(uuid4())))
        with pytest.raises(AuditIntegrityError, match=refusal):
            await service.planner_proposal_context(UUID(s.sid), base)
