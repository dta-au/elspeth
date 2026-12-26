"""Committed graph readers must distinguish corruption from an ordinary refusal."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from asgi_lifespan import LifespanManager
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import null, select, update
from sqlalchemy.engine import Engine

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.web.composer.source_demand import SOURCE_DATA_CONTRACT_USER_TERM, build_source_data_contract_draft
from elspeth.web.sessions.models import composer_completion_events_table, composition_states_table, session_operation_receipts_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.helpers.earlier_release_reviews import assert_checkpoint_integrity_body
from tests.unit.web.sessions.test_approved_file_prompt_keeps_guarantees import _save_state
from tests.unit.web.sessions.test_interpretation_events_routes import _make_session, _post, _state_ids, _uploaded_source_contract_state
from tests.unit.web.sessions.test_pending_interpretation_anchor_projection import (
    PLAIN_LABEL_PROMPT,
    _app_acquire,
    _fork_app,
    _two_step_state,
)
from tests.unit.web.sessions.test_routes import _install_stored_review_handlers
from tests.unit.web.workflow import test_workflow_inspect_routes as inspect_routes

inspect_app = inspect_routes.app


def _damage_metadata(engine: Engine, state_id: str) -> None:
    with engine.begin() as conn:
        result = conn.execute(update(composition_states_table).where(composition_states_table.c.id == state_id).values(metadata_=null()))
        assert result.rowcount == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["sessions/{sid}/shareable-files", "tutorial/{sid}/readiness"])
async def test_preview_refuses_unreadable_head(tmp_path: Path, endpoint: str) -> None:
    app = _fork_app(tmp_path)
    service = app.state.session_service
    async with (
        LifespanManager(app, startup_timeout=60, shutdown_timeout=60),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        login = await client.post("/api/auth/login", json={"username": "forkuser", "password": "testpass123"})
        assert login.status_code == 200, login.text
        session = await service.create_session("forkuser", "Preview", "local")
        context = _app_acquire(app, session.id)
        try:
            head = await _save_state(
                service, {"session_id": str(session.id), "operation": context}, _two_step_state(tmp_path, label_prompt=PLAIN_LABEL_PROMPT)
            )
        finally:
            service.session_operation_authority.release(context)
        _damage_metadata(app.state.session_engine, str(head.id))
        history = await service.get_state_versions(session.id)
        messages = await service.get_messages(session.id, limit=None)
        response = await client.get(
            "/api/" + endpoint.format(sid=session.id), headers={"Authorization": f"Bearer {login.json()['access_token']}"}
        )
        assert response.status_code == 500, response.text
        assert_checkpoint_integrity_body(response.json())
        assert await service.get_state_versions(session.id) == history
        assert await service.get_messages(session.id, limit=None) == messages
        with app.state.session_engine.connect() as conn:
            for table in (composer_completion_events_table, session_operation_receipts_table):
                assert conn.execute(select(table).where(table.c.session_id == str(session.id))).first() is None


def test_authorized_inspect_keeps_access_record_on_unreadable_target(inspect_app: TestClient, tmp_path: Path) -> None:
    _install_stored_review_handlers(inspect_app.app, tmp_path)
    inspect_routes._as(inspect_app, "carol")
    _damage_metadata(inspect_app.app.state.phase3_engine, inspect_routes.STATE)
    response = inspect_app.get(inspect_routes.URL)
    assert response.status_code == 500, response.text
    assert_checkpoint_integrity_body(response.json())
    (access,) = inspect_routes._access_rows(inspect_app)
    assert (access.requesting_principal, access.writer_principal, access.session_id) == (
        "carol",
        "workflow_inspect",
        inspect_routes.SESSION,
    )


@pytest.mark.asyncio
async def test_source_contract_resolution_refuses_unreadable_anchor(test_client: TestClient, tmp_path: Path) -> None:
    path = tmp_path / "upload.csv"
    path.write_text("colour,size\nred,10\n", encoding="utf-8")
    session_id = uuid4()
    engine = test_client.app.state.phase3_engine
    service = test_client.app.state.session_service
    with engine.begin() as conn:
        _make_session(conn, session_id=str(session_id), user_id="alice")
    graph = _uploaded_source_contract_state(str(path), required_fields=["colour"])
    data = CompositionStateData(sources=graph["sources"], nodes=graph["nodes"], metadata_=graph["metadata"], is_valid=False)
    anchor = await service.save_composition_state(session_id, data, provenance="tool_call")
    event = (
        await service.create_pending_interpretation_event(
            session_id=session_id,
            composition_state_id=anchor.id,
            affected_node_id="source",
            tool_call_id="call_data_contract",
            user_term=SOURCE_DATA_CONTRACT_USER_TERM,
            kind=InterpretationKind.SOURCE_DATA_CONTRACT,
            llm_draft=build_source_data_contract_draft(["colour"], ("colour", "size")),
            model_identifier="anthropic/test-model",
            model_version="1",
            provider="anthropic",
            composer_skill_hash="0" * 64,
        )
    ).event
    head = await service.save_composition_state(session_id, data, provenance="tool_call")
    assert head.id != anchor.id
    _damage_metadata(engine, str(anchor.id))
    states = _state_ids(test_client, session_id)
    messages = await service.get_messages(session_id, limit=None)
    events = await service.list_interpretation_events(session_id, status="all")
    response = await _post(
        test_client,
        f"/api/sessions/{session_id}/interpretations/{event.id}/resolve",
        json={"choice": "accepted_as_drafted"},
    )
    assert response.status_code == 500, response.text
    assert response.json()["detail"] == {
        "code": "interpretation_audit_integrity_error",
        "message": "Interpretation resolution hit an audit-integrity anomaly.",
    }
    assert _state_ids(test_client, session_id) == states
    assert await service.get_messages(session_id, limit=None) == messages
    assert await service.list_interpretation_events(session_id, status="all") == events
