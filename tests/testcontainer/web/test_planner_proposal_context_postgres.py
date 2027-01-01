"""PostgreSQL gives the planner the waiting proposal as of one moment, and never makes it wait for a writer."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from secrets import token_bytes
from uuid import UUID, uuid4

import pytest
from pydantic import SecretBytes
from sqlalchemy import event, update
from sqlalchemy.engine import Connection, make_url
from tests.integration.web.composer._planner_session import accept, begin, emit, listing, request, text, world

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.web.composer.pipeline_proposal import AbsentBase, PresentBase, composition_content_hash
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import composition_proposals_table
from elspeth.web.sessions.schema import initialize_session_schema

pytestmark = pytest.mark.testcontainer


@pytest.fixture()
def stores(external_deployment_postgres_url: str, tmp_path: Path) -> Iterator[dict[str, object]]:
    """Both stores of the Web on PostgreSQL, as in a real deployment."""
    names = {"session_db_url": f"planner_session_{uuid4().hex}", "landscape_url": f"planner_landscape_{uuid4().hex}"}
    urls = {
        key: make_url(external_deployment_postgres_url).set(database=name).render_as_string(hide_password=False)
        for key, name in names.items()
    }
    control = create_session_engine(external_deployment_postgres_url, isolation_level="AUTOCOMMIT")
    try:
        with control.connect() as conn:
            for name in names.values():
                conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
        try:
            engine = create_session_engine(urls["session_db_url"])
            try:
                initialize_session_schema(engine)
            finally:
                engine.dispose()
            with LandscapeDB.from_url(urls["landscape_url"]):
                pass
            # Such a server asks for proper keys and for folders that exist.
            for folder in ("", "blobs", "payloads"):
                (tmp_path / "work" / folder).mkdir(mode=0o700)
            keys = {"secret_key": uuid4().hex + uuid4().hex, "shareable_link_signing_key": SecretBytes(token_bytes(32))}
            yield {**urls, **keys, "payload_store_path": tmp_path / "work" / "payloads"}
        finally:
            with control.connect() as conn:
                for name in names.values():
                    conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        control.dispose()


def _revise(messages):
    draft = request(messages)["proposal_context"]["waiting"]["pipeline"]
    [gate] = [node for node in draft["nodes"] if node["id"] == "split"]
    gate["condition"] = "row['amount'] > 650"
    return emit(draft)


@pytest.mark.asyncio
async def test_the_planner_gets_the_waiting_draft_and_then_each_decision(tmp_path, monkeypatch, stores) -> None:
    async with world(tmp_path, monkeypatch, "auto_commit", settings=stores) as s:
        assert s.app.state.session_engine.dialect.name == "postgresql"
        service, sid = s.app.state.session_service, UUID(s.sid)
        assert await service.planner_proposal_context(sid, AbsentBase()) == {}
        first, _ = await begin(s)
        assert (await s.send("Make the threshold 650", _revise)).st == "completed"
        [second] = [p for p in await listing(s) if p["id"] != first["id"]]
        context = await service.planner_proposal_context(sid, AbsentBase())
        assert context["waiting"]["id"] == second["id"] and "last_decision" not in context
        assert context["waiting"]["pipeline"]["nodes"][1]["condition"] == "row['amount'] > 650"

        status, closed = await s.r("POST", f"/proposals/{second['id']}/reject", json={})
        assert status == 200 and closed["status"] == "rejected"
        assert (await s.send("What now?", text("Would you like to change it?"))).st == "completed"
        context = request(s.prov.seen[0][0])["proposal_context"]
        assert context["waiting"]["id"] == first["id"]
        assert context["last_decision"] == {"id": second["id"], "outcome": "rejected"}

        assert (await accept(s, first))[0] == 200
        record = await service.get_current_state(sid)
        base = PresentBase(state_id=record.id, composition_content_hash=composition_content_hash(state_from_record(record)))
        assert await service.planner_proposal_context(sid, base) == {"last_decision": {"id": first["id"], "outcome": "accepted"}}


@pytest.mark.asyncio
async def test_the_read_sees_one_moment_and_waits_for_no_writer(tmp_path, monkeypatch, stores) -> None:
    async with world(tmp_path, monkeypatch, "explicit_approve", settings=stores) as s:
        old, _ = await begin(s)
        engine, service, sid = s.app.state.session_engine, s.app.state.session_service, UUID(s.sid)
        row = composition_proposals_table.c
        change = update(composition_proposals_table).where(row.id == old["id"]).values(audit_event_id=str(uuid4()))

        # A writer that has changed the row and not committed yet holds nobody up.
        with engine.connect() as writer, writer.begin() as transaction:
            writer.execute(change)
            context = await asyncio.wait_for(service.planner_proposal_context(sid, AbsentBase()), timeout=60)
            transaction.rollback()
        assert context["waiting"]["id"] == old["id"]

        # The same change, committed between the first statement of the read and the next one.
        levels: list[str] = []

        def commit_in_between(conn: Connection, _cursor, statement: str, *_rest) -> None:
            if levels or "composition_proposals" not in statement or not statement.lstrip().startswith("SELECT"):
                return
            levels.append(conn.connection.driver_connection.execute("SHOW transaction_isolation").fetchone()[0])
            other = create_session_engine(stores["session_db_url"])
            try:
                with other.begin() as second:
                    second.execute(change)
            finally:
                other.dispose()

        event.listen(engine, "after_cursor_execute", commit_in_between)
        try:
            context = await service.planner_proposal_context(sid, AbsentBase())
        finally:
            event.remove(engine, "after_cursor_execute", commit_in_between)
        assert levels == ["repeatable read"]
        assert context["waiting"]["id"] == old["id"]

        # The next read sees the damaged row and refuses it. Later work on the same pool has the usual level again.
        with pytest.raises(AuditIntegrityError, match="pending pipeline proposal row authority binding is malformed"):
            await service.planner_proposal_context(sid, AbsentBase())
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SHOW transaction_isolation").scalar_one() == "read committed"
