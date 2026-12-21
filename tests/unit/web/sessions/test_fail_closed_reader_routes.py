"""Stored-row read failures remain server failures at session-scoped routes."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

from elspeth.contracts.session_operation import SessionOperationKind
from tests.helpers.session_fences import seed_live_operation_context
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.blobs.test_routes import _make_app
from tests.unit.web.blobs.test_service import _seed_active_run


def _session(client: SyncASGITestClient) -> str:
    response = client.post("/api/sessions", json={"title": "Reader"})
    assert response.status_code == 201
    return str(response.json()["id"])


def test_blob_reader_missing_session_response_is_stable(tmp_path) -> None:
    app, _, _ = _make_app(tmp_path)
    with SyncASGITestClient(app) as client:
        response = client.get(f"/api/sessions/{uuid4()}/blobs")
    assert response.status_code == 404
    assert response.json() == {"detail": "Session not found"}


def test_blob_reader_corrupt_session_is_server_error(tmp_path) -> None:
    app, service, _ = _make_app(tmp_path)
    with SyncASGITestClient(app, raise_server_exceptions=False) as client:
        session_id = _session(client)
        with service._engine.begin() as conn:
            conn.exec_driver_sql("UPDATE sessions SET forked_from_session_id = ? WHERE id = ?", ("invalid-uuid", session_id))
        response = client.get(f"/api/sessions/{session_id}/blobs")
    assert response.status_code == 500


def test_session_reader_missing_session_response_is_stable(tmp_path) -> None:
    app, _, _ = _make_app(tmp_path)
    with SyncASGITestClient(app) as client:
        response = client.get(f"/api/sessions/{uuid4()}")
    assert response.status_code == 404
    assert response.json() == {"detail": "Session not found"}


def test_session_reader_corrupt_session_is_server_error(tmp_path) -> None:
    app, service, _ = _make_app(tmp_path)
    with SyncASGITestClient(app, raise_server_exceptions=False) as client:
        session_id = _session(client)
        with service._engine.begin() as conn:
            conn.exec_driver_sql("UPDATE sessions SET forked_from_session_id = ? WHERE id = ?", ("invalid-uuid", session_id))
        response = client.get(f"/api/sessions/{session_id}")
    assert response.status_code == 500


def test_run_story_missing_run_response_is_stable(tmp_path) -> None:
    app, _, _ = _make_app(tmp_path)
    with SyncASGITestClient(app) as client:
        session_id = _session(client)
        response = client.get(f"/api/sessions/{session_id}/runs/{uuid4()}/audit-story")
    assert response.status_code == 404
    assert response.json() == {"detail": "Run not found"}


def test_run_story_corrupt_run_is_server_error(tmp_path) -> None:
    app, service, _ = _make_app(tmp_path)
    with SyncASGITestClient(app, raise_server_exceptions=False) as client:
        session_id = _session(client)
        compose = seed_live_operation_context(service._engine, UUID(session_id), operation_kind=SessionOperationKind.COMPOSE)
        run_id = asyncio.run(
            _seed_active_run(
                service._engine,
                UUID(session_id),
                session_operation_context=compose,
                source={"plugin": "csv", "on_success": "rows", "options": {"path": "input.csv"}, "on_validation_failure": "discard"},
            )
        )
        with service._engine.begin() as conn:
            conn.exec_driver_sql("UPDATE runs SET started_at = ? WHERE id = ?", ("invalid-datetime", run_id))
        response = client.get(f"/api/sessions/{session_id}/runs/{run_id}/audit-story")
    assert response.status_code == 500
