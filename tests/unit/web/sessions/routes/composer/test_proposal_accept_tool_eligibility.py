"""Ordinary acceptance only replays tools that can be staged for approval."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import func, select
from tests.helpers.proposal_admission import staged_display
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.sessions.test_routes import _create_test_composition_proposal, _make_app

from elspeth.contracts.hashing import stable_hash
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.tools import ToolResult
from elspeth.web.sessions.models import proposal_blob_effect_receipts_table
from elspeth.web.sessions.routes.composer import proposals as routes


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        pytest.param("list_sources", {}, id="discovery"),
        pytest.param(
            "create_blob",
            {"filename": "report.csv", "mime_type": "text/csv", "content": "value\n1\n"},
            id="immediate-blob",
        ),
        pytest.param(
            "request_interpretation_review",
            {"affected_node_id": "n", "kind": "vague_term", "user_term": "units", "llm_draft": "count"},
            id="interpretation-review",
        ),
        pytest.param("request_advisor_hint", {}, id="advisor-hint"),
    ],
)
def test_accept_rejects_ineligible_stored_tool_without_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str, arguments: dict[str, Any]
) -> None:
    app, service = _make_app(tmp_path)
    client = TestClient(app)
    created = client.post("/api/sessions", json={"title": "Proposal eligibility"})
    assert created.status_code == 201, created.text
    session_id = UUID(created.json()["id"])
    message = asyncio.run(service.add_message(session_id, "user", "Review this proposal", writer_principal="route_user_message"))
    proposal = asyncio.run(
        _create_test_composition_proposal(
            service,
            session_id=session_id,
            tool_call_id="stored-tool",
            tool_name=tool_name,
            summary="Replay stored proposal",
            rationale="Operator requested review",
            affects=("graph",),
            arguments_json=arguments,
            arguments_redacted_json=staged_display(tool_name, arguments),
            base_state_id=None,
            actor="composer-web:user:alice",
            user_message_id=message.id,
            composer_model_identifier="test-model",
            composer_model_version="test-model-v1",
            composer_provider="test",
            composer_skill_hash=stable_hash("test-skill"),
            tool_arguments_hash=stable_hash(arguments),
        )
    )
    real_dispatch = routes.execute_tool
    dispatched: list[str] = []

    def observe_dispatch(name: str, *args: Any, **kwargs: Any) -> ToolResult:
        dispatched.append(name)
        return real_dispatch(name, *args, **kwargs)

    monkeypatch.setattr(routes, "execute_tool", observe_dispatch)
    endpoint = f"/api/sessions/{session_id}/proposals/{proposal.id}/accept"
    response = client.post(endpoint)
    assert dispatched == []
    assert response.status_code == 422, response.text
    assert response.content == (
        b'{"detail":{"detail":"This tool cannot be accepted from a stored proposal, so nothing was applied. '
        b'The proposal has been automatically rejected.","error_type":"proposal_tool_not_eligible",'
        b'"tool_name":"' + tool_name.encode() + b'"}}'
    )

    # Read the persisted session again over HTTP, independently of acceptance.
    reloaded = client.get(f"/api/sessions/{session_id}/proposals")
    assert reloaded.status_code == 200, reloaded.text
    (row,) = reloaded.json()
    assert row["id"] == str(proposal.id)
    assert row["status"] == "rejected"
    assert row["committed_state_id"] is None
    event_url = f"/api/sessions/{session_id}/proposal-events"
    audit = client.get(event_url)
    assert audit.status_code == 200, audit.text
    creation, rejection = audit.json()
    assert creation["event_type"] == "proposal.created"
    assert rejection["event_type"] == "proposal.rejected"
    assert rejection["id"] == row["audit_event_id"]
    assert rejection["proposal_id"] == str(proposal.id)
    assert rejection["actor"] == "system:proposal-ineligible:user:alice"
    assert rejection["payload"] == {
        "schema": "tool_proposal_rejected.v1",
        "status": "rejected",
        "operation_status": "failed",
        "error_code": "proposal_tool_not_eligible",
    }

    assert client.post(endpoint).status_code == 409
    assert client.get(event_url).json() == [creation, rejection]
    assert dispatched == []
    assert asyncio.run(service.get_current_state(session_id)) is None
    assert asyncio.run(BlobServiceImpl(service._engine, tmp_path).list_blobs(session_id)) == []
    with service._engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(proposal_blob_effect_receipts_table)).scalar_one() == 0
