"""Compare the public responses with the card and its immutable version."""

import tracemalloc
from time import perf_counter
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from tests.unit.web.sessions.routes.composer import test_decision_cards_follow_the_draft as t

pytestmark = pytest.mark.asyncio


async def fetch(h, path=""):
    async with AsyncClient(transport=ASGITransport(app=h.app), base_url="http://test") as client:
        response = await client.get(f"/api/sessions/{h.session_id}/interpretations{path}")
        assert response.status_code == 200, response.text
        return response.json()["events"]


@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize("surface", ["card", "click", "reload", "later"])
async def test_history(tmp_path, monkeypatch, mode, surface):
    h = await t._gate_session(tmp_path, monkeypatch, mode, decided=False)
    await t._write(h, ("upsert_node", {**t.DECIDED_GATE, "condition": t.LOWER}))
    (card,) = await t._open_cards(h)
    assert t._facts(card) == t._gate_facts(t.LOWER)
    if surface == "card":
        return

    async def no_extra_read(*args, **kwargs):
        pytest.fail("resolution already has the reviewed version")

    with monkeypatch.context() as scoped:
        scoped.setattr(h.service, "get_state_in_session", no_extra_read)
        response = await t._decide(h, UUID(card["id"]))
    assert response.status_code == 200, response.text
    if surface == "later":
        await t._write(h, ("upsert_node", {**t.DECIDED_GATE, "condition": "row['score'] >= 65"}))
        assert t._facts((await t._open_cards(h))[0]) == t._gate_facts("row['score'] >= 65")
    event = response.json()["event"] if surface == "click" else next(e for e in await fetch(h) if e["id"] == card["id"])
    state = t.state_from_record(await h.service.get_state_in_session(UUID(event["composition_state_id"]), h.session_id))
    assert next(n for n in state.nodes if n.id == "g").condition == t.LOWER
    assert event["accepted_value"] == t.ROW["draft"]
    assert event["decision"] == card["decision"], surface


async def test_automatic(tmp_path, monkeypatch):
    h = await t._harness(tmp_path, monkeypatch, "auto_commit", seed=t._only_source_and_output)
    async with AsyncClient(transport=ASGITransport(app=h.app), base_url="http://test") as client:
        r = await client.post(f"/api/sessions/{h.session_id}/interpretations/opt_out")
        assert r.status_code == 200, r.text
    await t._write(h, ("upsert_node", t.DECIDED_GATE))
    rows = await fetch(h, "/opt_out_summary")
    (marker,) = [e for e in rows if e["user_term"] is None]
    assert marker["decision"] is None
    (gate,) = [e for e in rows if e["user_term"] == t.ROW["user_term"]]
    assert gate["decision"] and t._facts(gate) == t._gate_facts(t.UPPER)


@pytest.mark.slow
async def test_measure_200(tmp_path, monkeypatch):
    h = await t._harness(tmp_path, monkeypatch, "auto_commit", seed=t._only_source_and_output)
    ids = {}
    for i in range(200):
        await t._write(h, ("upsert_node", {**t.DECIDED_GATE, "condition": f"row['score'] >= {i}"}))
        (card,) = await t._open_cards(h)
        ids[card["id"]] = card["decision"]
        assert (await t._decide(h, UUID(card["id"]))).status_code == 200
    reads = []
    original = h.service.get_state_in_session

    async def count(state_id, *args, **kwargs):
        reads.append(state_id)
        return await original(state_id, *args, **kwargs)

    monkeypatch.setattr(h.service, "get_state_in_session", count)
    tracemalloc.start()
    try:
        start = perf_counter()
        rows = await fetch(h)
        print(
            "200 approvals",
            perf_counter() - start,
            "seconds",
            len(reads),
            "reads",
            tracemalloc.get_traced_memory()[1],
            "peak traced bytes",
        )
    finally:
        tracemalloc.stop()
    assert len(ids) == 200 and {e["id"]: e["decision"] for e in rows if e["decision"]} == ids
    assert len(reads) == len(set(reads))


async def test_scoped_unreadable_version(tmp_path, monkeypatch):
    from elspeth.web.sessions.graph_recovery import UnreadableCheckpoint

    h = await t._gate_session(tmp_path, monkeypatch, "auto_commit", decided=False)
    (first,) = await t._open_cards(h)
    assert (await t._decide(h, UUID(first["id"]))).status_code == 200
    await t._write(h, ("upsert_node", {**t.DECIDED_GATE, "condition": t.LOWER}))
    (second,) = await t._open_cards(h)
    assert (await t._decide(h, UUID(second["id"]))).status_code == 200
    original = h.service.get_state_in_session
    key = UUID(first["composition_state_id"])
    record = await original(key, h.session_id)

    async def read(state_id, session_id):
        if state_id == key:
            assert session_id == h.session_id
            raise UnreadableCheckpoint("unreadable", session_id=session_id, state_id=key, version=record.version)
        return await original(state_id, session_id)

    monkeypatch.setattr(h.service, "get_state_in_session", read)
    rows = {e["id"]: e for e in await fetch(h)}
    bad = rows[first["id"]]["decision"]
    assert bad and bad["refusal"] and not bad["facts"]
    assert rows[second["id"]]["decision"] == second["decision"]


async def test_reopened_without_model_text(tmp_path, monkeypatch):
    h = await t._gate_session(tmp_path, monkeypatch, "auto_commit", decided=True)
    await t._write(h, ("upsert_node", {**t.GATE, "condition": t.LOWER}))
    (card,) = await t._open_cards(h)
    assert card["decision"]["llm_gave_text"] is False
    assert t._facts(card) == t._gate_facts(t.LOWER)
    response = await t._decide(h, UUID(card["id"]))
    assert response.status_code == 200, response.text
    assert response.json()["event"]["decision"] == card["decision"]
    saved = next(e for e in await fetch(h) if e["id"] == card["id"])
    assert saved["decision"] == card["decision"]
