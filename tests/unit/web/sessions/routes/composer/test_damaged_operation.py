"""A damaged envelope refuses its session. An unreadable body ends only its request."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import insert, select
from structlog.testing import capture_logs
from tests.fixtures import composer_operation_store
from tests.fixtures.composer_fakes import DelayedComposerFake
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.helpers.composer_operations import build_composer_operation_app, install_composer_async_worker, message_body, recompose_body
from tests.unit.web.coordination.test_composer_operation_authority import _store_operations, _stored_rows, admit
from tests.unit.web.sessions.test_routes import _ExecutionServiceStub, _session_app

from elspeth.web.sessions.composer_operation_errors import request_cancelled_error
from elspeth.web.sessions.composer_operations import ComposerOperationDamagedError, ComposerOperationError, ComposerOperationFenceLost
from elspeth.web.sessions.models import sessions_table, token_usage_ledger_table
from elspeth.web.sessions.schemas import ComposerOperationStreamTerminalFrame, SendMessageRequest

operation_store = composer_operation_store.operation_store
_RESEND = "This request could not be read and was not carried out. Please send it again."

_DAMAGE = {
    "field": "request_id = ''",
    "digest": "request_hash = '" + "0" * 64 + "', request_id = ''",
    "timestamp": "updated_at = 'not a time'",
    "text": "request_id = CAST(X'ff' AS TEXT)",
}
_REFUSAL = {
    "error_type": "composer_operation_damaged",
    "detail": (
        "A stored request in this session is damaged and cannot continue. Your other sessions are not affected. "
        "If this session accepts no new messages, archive it and start a new one."
    ),
}


def _client(setup) -> httpx.AsyncClient:
    # A server error must reach the test as a response, as it reaches a browser.
    transport = httpx.ASGITransport(app=setup.app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test", headers={"Authorization": f"Bearer {setup.token}"})


def _damage(engine, operation_id: str, assignment: str, *values: str) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_composer_async_operations_transition_guard")
        changed = conn.exec_driver_sql(f"UPDATE composer_async_operations SET {assignment} WHERE operation_id = ?", (*values, operation_id))
        assert changed.rowcount == 1


def _record_usage(engine, session_id: str) -> None:
    """Give a session the durable history that makes its removal an archive."""
    with engine.begin() as conn:
        conn.execute(
            insert(token_usage_ledger_table).values(
                entry_id=str(uuid4()), source="composer", session_id=session_id, model="test/model", recorded_at=datetime.now(UTC)
            )
        )


def _stored(engine):
    with engine.connect() as conn:
        return conn.exec_driver_sql(
            "SELECT hex(operation_id), status, hex(request_id), hex(updated_at), attempt, cancel_requested_at"
            " FROM composer_async_operations ORDER BY rowid"
        ).all()


def _assert_refused(response: httpx.Response) -> None:
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail.pop("request_id")
    assert detail == _REFUSAL
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["messages", "recompose"])
@pytest.mark.parametrize("damage", ["malformed", "digest", "invalid-utf8"])
async def test_unreadable_body_ends_the_request_and_allows_another_message(tmp_path, route: str, damage: str) -> None:
    setup = await build_composer_operation_app(tmp_path)
    setup.composer.release.set()
    state = setup.app.state
    body = message_body("Private request text") if route == "messages" else recompose_body(uuid4())
    operation_id = body["operation_id"]
    session = f"/api/sessions/{setup.session_id}"
    operation = f"{session}/operations/{operation_id}"
    async with _client(setup) as client:
        accepted = await client.post(f"{session}/{route}", json=body)
        assert accepted.status_code == 202, accepted.text
        if damage == "digest":
            changed = (
                message_body("Changed private text", operation_id=operation_id)
                if route == "messages"
                else recompose_body(uuid4(), operation_id=operation_id)
            )
            _damage(state.session_engine, operation_id, "request_json = ?", json.dumps(changed))
        elif damage == "malformed":
            _damage(state.session_engine, operation_id, "request_json = ?", "{Private request text")
        else:
            _damage(state.session_engine, operation_id, "request_json = CAST(X'ff' AS TEXT)")
        with capture_logs() as logs:
            await state.composer_async_worker.run_until_idle()
        assert setup.composer.calls == 0
        assert "Private request text" not in str(logs)
        assert "Changed private text" not in str(logs)
        (report,) = [entry for entry in logs if entry["event"] == "composer_operation.request_unreadable"]
        assert (report["session_id"], report["operation_id"]) == (str(setup.session_id), operation_id)
        assert report["reason"]
        assert not any(entry["event"] == "composer_operation.owner_unsettled" for entry in logs)

        polled = await client.get(operation)
        assert polled.status_code == 200, polled.text
        snapshot = polled.json()
        assert snapshot["status"] == "failed"
        error = snapshot["error"]
        assert (error["failure_code"], error["http_status"], error["error_type"]) == ("http_error", 409, "composer_request_unreadable")
        assert error["body"]["error_type"] == "composer_request_unreadable"
        assert error["body"]["detail"] == _RESEND
        assert error["body"]["request_id"] == accepted.headers["X-Request-ID"]

        # The observer follows the terminal status frame with an authenticated GET for the text.
        stream = await client.get(f"{operation}/stream")
        assert stream.status_code == 200, stream.text
        (data,) = [line.removeprefix("data: ") for line in stream.iter_lines() if line.startswith("data: ")]
        frame = ComposerOperationStreamTerminalFrame.model_validate_json(data, strict=True)
        assert (frame.session_id, frame.operation_id, frame.payload.status) == (str(setup.session_id), operation_id, "failed")
        assert (await client.get(operation)).json() == snapshot
        replay = await client.post(f"{session}/{route}", json=body)
        assert replay.status_code == 202 and replay.json()["status"] == "failed"
        again = await client.post(f"{session}/messages", json=message_body("Try again"))
        assert again.status_code == 202, again.text


@pytest.mark.asyncio
async def test_worker_settles_unreadable_bodies_and_serves_the_next_user(tmp_path, operation_store) -> None:
    engine, _repository, authority, service, _sid = operation_store
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="bob")
        grant_test_pipeline_user(conn, identity_id="bob")
    app, _ = _session_app(tmp_path, engine, "bob", max_upload_bytes=10 * 1024 * 1024, quota_enabled=False)
    app.state.session_service = service
    composer = DelayedComposerFake()
    composer.release.set()
    app.state.composer_service = composer
    worker = install_composer_async_worker(app)
    envelope = _store_operations(operation_store, 1, damaged=True)
    before = _stored_rows(operation_store, envelope)
    unreadable = _store_operations(operation_store, 32, first=1, request_json="{")
    unreadable += _store_operations(operation_store, 32, first=33, request_hash="0" * 64)
    other = await service.create_session(user_id="bob", title="Next", auth_provider_type="local")
    request = SendMessageRequest(operation_id=str(uuid4()), content="Next user")
    # Give the sound job a place behind a full page before the worker starts.
    _, fresh = admit(authority, other.id, request, actor="bob", maximum=65)
    assert fresh
    await worker.run_until_idle()
    rows = _stored_rows(operation_store, unreadable)
    assert len(rows) == 64
    for row in rows:
        assert (row.status, row.settled_by, row.attempt, row.started_at, row.request_json) == ("failed", "settle_unstarted", 1, None, None)
        error = ComposerOperationError.model_validate_json(row.result_json, strict=True)
        assert (error.error_type, error.body["detail"]) == ("composer_request_unreadable", _RESEND)
    assert _stored_rows(operation_store, envelope) == before
    assert authority.get(session_id=other.id, operation_id=request.operation_id).status == "completed"
    assert composer.messages == ["Next user"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["cancel", "reclaim", "envelope"])
async def test_unreadable_request_respects_changes_after_claim(tmp_path, change: str) -> None:
    setup = await build_composer_operation_app(tmp_path)
    state = setup.app.state
    authority = state.composer_async_operation_authority
    record, _ = admit(authority, setup.session_id, actor="transport-user")
    (claim,) = authority.claim_next(limit=1)
    _damage(state.session_engine, record.operation_id, "request_json = '{'")
    if change == "cancel":
        authority.request_cancel(session_id=setup.session_id, operation_id=record.operation_id, cancelled_failure=request_cancelled_error)
        await state.composer_async_worker._job(claim)
        settled = authority.get(session_id=setup.session_id, operation_id=record.operation_id)
        assert settled.failure_code == "request_cancelled"
    else:
        if change == "reclaim":
            authority.release_claim(claim)
            (replacement,) = authority.claim_next(limit=1)
            assert replacement.attempt == claim.attempt + 1
        else:
            _damage(state.session_engine, record.operation_id, "request_id = ''")
        before = _stored(state.session_engine)
        with pytest.raises(ComposerOperationFenceLost if change == "reclaim" else ComposerOperationDamagedError):
            await state.composer_async_worker._job(claim)
        assert _stored(state.session_engine) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("durable_history", [False, True], ids=["deleted", "archived"])
@pytest.mark.parametrize("damage", _DAMAGE)
async def test_damaged_request_refuses_its_session_and_leaves_the_others(tmp_path, damage: str, durable_history: bool) -> None:
    setup = await build_composer_operation_app(tmp_path)
    # Only a started application has its execution service; archiving needs its locks.
    setup.app.state.execution_service = _ExecutionServiceStub()
    engine = setup.app.state.session_engine
    other = await setup.app.state.session_service.create_session(
        user_id="transport-user", title="Another session", auth_provider_type="local"
    )
    operation_id = str(uuid4())
    async with _client(setup) as client:
        sessions = f"/api/sessions/{setup.session_id}"
        accepted = await client.post(f"{sessions}/messages", json=message_body("Build", operation_id=operation_id))
        assert accepted.status_code == 202, accepted.text
        if durable_history:
            _record_usage(engine, str(setup.session_id))
        _damage(engine, operation_id, _DAMAGE[damage])
        before = _stored(engine)

        operation = f"{sessions}/operations/{operation_id}"
        _assert_refused(await client.post(f"{sessions}/messages", json=message_body("Build more")))
        _assert_refused(await client.post(f"{sessions}/messages", json=message_body("Build", operation_id=operation_id)))
        _assert_refused(await client.get(operation))
        _assert_refused(await client.post(f"{operation}/cancel"))
        _assert_refused(await client.get(f"{operation}/stream"))
        assert _stored(engine) == before

        sound = await client.post(f"/api/sessions/{other.id}/messages", json=message_body("Build"))
        assert sound.status_code == 202, sound.text
        read = await client.get(f"/api/sessions/{other.id}/operations/{sound.json()['operation_id']}")
        assert read.status_code == 200, read.text

        # The way out that the refusal names.
        archived = await client.delete(sessions)
        assert archived.status_code == 204, archived.text
        listed = await client.get("/api/sessions")
        assert [row["id"] for row in listed.json()] == [str(other.id)]
        started = await client.post("/api/sessions", json={"title": "A new session"})
        assert started.status_code == 201, started.text
        again = await client.post(f"/api/sessions/{started.json()['id']}/messages", json=message_body("Build"))
        assert again.status_code == 202, again.text
    with engine.connect() as conn:
        archived_at = conn.execute(select(sessions_table.c.archived_at).where(sessions_table.c.id == str(setup.session_id))).scalars().all()
    if durable_history:
        # Archiving hides the session and keeps the damaged record as it was.
        assert len(archived_at) == 1 and archived_at[0] is not None
        assert before[0] in _stored(engine)
    else:
        assert archived_at == []
        assert before[0] not in _stored(engine)


@pytest.mark.asyncio
@pytest.mark.parametrize("assignment", ["request_id = CAST(X'ff' AS TEXT)", "result_sha256 = '" + "0" * 64 + "'"], ids=["text", "digest"])
async def test_a_damaged_finished_request_refuses_its_reads_but_not_a_new_message(tmp_path, assignment: str) -> None:
    setup = await build_composer_operation_app(tmp_path)
    engine = setup.app.state.session_engine
    operation_id = str(uuid4())
    async with _client(setup) as client:
        sessions = f"/api/sessions/{setup.session_id}"
        accepted = await client.post(f"{sessions}/messages", json=message_body("Build", operation_id=operation_id))
        assert accepted.status_code == 202, accepted.text
        stopped = await client.post(f"{sessions}/operations/{operation_id}/cancel")
        assert stopped.json()["status"] == "failed", stopped.text
        _damage(engine, operation_id, assignment)
        _assert_refused(await client.get(f"{sessions}/operations/{operation_id}"))
        _assert_refused(await client.get(f"{sessions}/operations"))
        sent = await client.post(f"{sessions}/messages", json=message_body("Build again"))
        assert sent.status_code == 202, sent.text
