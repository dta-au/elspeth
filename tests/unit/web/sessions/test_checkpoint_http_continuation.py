"""A refused HTTP turn can continue in the same session after an advertised rollback."""

from __future__ import annotations

import asyncio
import time
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from elspeth.web.composer.availability import ComposerAvailability
from elspeth.web.composer.service import ComposerServiceImpl
from elspeth.web.sessions.graph_recovery import checkpoint_data, empty_recovery_state, read_editable_checkpoint
from elspeth.web.sessions.models import quota_provider_attempts_table
from tests.helpers.composer_operations import SettledComposerOperation, message_body, settle_composer_operation
from tests.integration.web.conftest import (
    _build_audit_readiness_app,
    _lifespan_test_client,
    _save_composition_state_with_compose_authority,
    _seed_session_with_state_async,
)
from tests.unit.web.composer._helpers import _make_settings
from tests.unit.web.composer.test_pipeline_planner import _response_with_call_id
from tests.unit.web.sessions.test_revert_checkpoint_recovery import _damage, _history


@pytest.mark.parametrize(
    ("damage", "empty"),
    [("bad-envelope", False), ("dangling-edge", False), ("missing-metadata", False), ("bad-envelope", True)],
)
def test_failed_turn_reverts_and_resumes_same_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, empty: bool) -> None:
    app = _build_audit_readiness_app(tmp_path, authed_user_id="alice")
    service = app.state.session_service
    model = "anthropic/claude-opus-4-7"
    requests = []
    reply = "I parked the draft. Which part should we edit next?"

    async def provider(**kwargs):
        requests.append(kwargs)
        return _response_with_call_id("pause", "handoff_to_user", {"action": "park", "message": reply})

    monkeypatch.setattr("litellm.acompletion", provider)
    with _lifespan_test_client(app) as client:
        composer = ComposerServiceImpl.for_trained_operator(
            catalog=app.state.catalog_service,
            settings=_make_settings(data_dir=tmp_path, composer_model=model),
            sessions_service=service,
            session_engine=app.state.session_engine,
        )
        monkeypatch.setattr(composer, "_availability", ComposerAvailability(True, model, "anthropic"))
        app.state.composer_service = composer
        sid = asyncio.run(_seed_session_with_state_async(app, user_id="alice"))
        target = asyncio.run(service.get_current_state(sid))
        assert target is not None
        head = asyncio.run(
            _save_composition_state_with_compose_authority(service, sid, checkpoint_data(empty_recovery_state()), provenance="session_seed")
        )
        if empty:
            _damage(service, target.id, "bad-gates")
        _damage(service, head.id, damage)
        before = _history(service)
        base = f"/api/sessions/{sid}"

        def send(state_id: UUID, content: str) -> SettledComposerOperation:
            body = message_body(content, state_id=state_id)
            accepted = client.post(base + "/messages", json=body)
            assert accepted.status_code == 202, accepted.text
            terminal = client.run_in_one_loop(partial(settle_composer_operation, session_id=sid, operation_id=body["operation_id"]))
            # The terminal row can be visible before the worker releases its lease.
            deadline = time.monotonic() + 10
            while app.state.composer_async_worker._jobs:
                assert time.monotonic() < deadline, "the composer worker still owns the operation"
                time.sleep(0.005)
            return SettledComposerOperation(accepted, terminal)

        refused = send(head.id, "Explain the current pipeline.")
        assert refused.final.json()["status"] == "failed"
        status, error = refused.error()
        assert status == 500 and error["error_type"] == "audit_integrity_error"
        assert error["reason"] == "stored_graph_unavailable"
        assert _history(service) == before
        assert asyncio.run(service.get_composition_head(sid)).state_id == head.id
        failed_rows = asyncio.run(service.get_messages(sid, limit=None))
        assert [row.role for row in failed_rows] == ["audit"]
        unavailable = client.get(base + "/state")
        assert unavailable.status_code == 409
        locator = unavailable.json()["detail"]
        assert locator["error_type"] == "composition_state_unavailable"
        assert locator["state_id"] == str(head.id) and locator["version"] == head.version
        advertised = locator["revert_target"]
        assert advertised == ("empty" if empty else {"state_id": str(target.id), "version": target.version})
        restored = client.post(
            base + "/state/revert",
            json={
                "operation_id": str(uuid4()),
                "expected_current_state_id": locator["state_id"],
                "state_id": advertised if empty else advertised["state_id"],
            },
        )
        assert restored.status_code == 200, restored.text
        refreshed = client.get(base + "/state")
        assert refreshed.status_code == 200
        current = refreshed.json()
        assert current["id"] == restored.json()["id"] and current["version"] == head.version + 1
        assert current["derived_from_state_id"] == (None if empty else str(target.id))
        assert current["session_id"] == str(sid)
        history = _history(service)
        assert history[:-1] == before and history[-1]["id"] == current["id"]
        assert not requests
        with app.state.session_engine.connect() as conn:
            assert conn.execute(select(quota_provider_attempts_table)).all() == []
            actual = read_editable_checkpoint(conn, sid, UUID(current["id"]))
            expected = empty_recovery_state() if empty else read_editable_checkpoint(conn, sid, target.id)
            assert checkpoint_data(actual) == checkpoint_data(expected)

        resumed = send(UUID(current["id"]), "Pause and ask me what to edit next.")
        assert resumed.final.json()["status"] == "completed", resumed.final.text
        assert resumed.result()["message"]["content"] == reply
        (request,) = requests
        tools = {tool["function"]["name"] for tool in request["tools"]}
        assert "handoff_to_user" in tools and ("emit_pipeline_proposal" in tools) is empty
        with app.state.session_engine.connect() as conn:
            attempt = conn.execute(select(quota_provider_attempts_table)).one()
            assert attempt.settled_at is not None
        assert _history(service) == history
        rows = asyncio.run(service.get_messages(sid, limit=None))
        assert rows[: len(failed_rows)] == failed_rows
        assert [row.content for row in rows if row.role == "user"] == ["Pause and ask me what to edit next."]
