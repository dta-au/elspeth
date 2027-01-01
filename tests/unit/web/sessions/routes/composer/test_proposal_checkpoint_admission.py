"""Pending ordinary proposals replay as standalone editor checkpoints."""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.sessions.routes.composer.test_proposal_accept_terminal_refusal import _proposal
from tests.unit.web.sessions.test_routes import _make_app, _save_test_composition_state

from elspeth.web.composer.graph_recovery import qualify_editable_checkpoint
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.protocol import CompositionStateData


@pytest.mark.parametrize("endpoint", ["later", "first"], ids=["missing-endpoint", "existing-endpoint"])
def test_accept_pending_edge_requires_an_editable_checkpoint(tmp_path: Path, endpoint: str) -> None:
    app, service = _make_app(tmp_path)
    client = SyncASGITestClient(app)
    session_id = UUID(client.post("/api/sessions", json={"title": "Pending edge"}).json()["id"])
    base = asyncio.run(
        _save_test_composition_state(
            service,
            session_id,
            CompositionStateData(
                sources={},
                outputs=[{"name": "first", "plugin": "csv", "options": {}, "on_write_failure": "discard"}],
                edges=[],
                nodes=[
                    {
                        "id": "producer",
                        "node_type": "transform",
                        "plugin": "passthrough",
                        "input": "rows",
                        "on_success": "first",
                        "on_error": "discard",
                        "options": {"schema": {"mode": "observed"}},
                    }
                ],
                metadata_={"name": "Pending edge", "description": ""},
            ),
            provenance="session_seed",
        )
    )
    assert qualify_editable_checkpoint(state_from_record(base)).eligible
    proposal = _proposal(
        service,
        session_id,
        "upsert_edge",
        {"id": "next_edge", "from_node": "producer", "to_node": endpoint, "edge_type": "on_success"},
        base.id,
    )
    assert proposal.status == "pending"
    url = f"/api/sessions/{session_id}/proposals/{proposal.id}/accept"
    response = client.post(url)
    accepted = endpoint == "first"
    assert response.status_code == (200 if accepted else 422), response.text
    if not accepted:
        detail = response.json()["detail"]
        assert detail["error_type"] == "proposal_validation_failed"
        assert detail["tool_name"] == "upsert_edge"
        assert detail["validation_errors"][0]["error_code"] == "checkpoint_ineligible"
        assert "edge_unknown_node" in detail["detail"]

    assert client.post(url).status_code == 409
    current = asyncio.run(service.get_current_state(session_id))
    assert current is not None
    graph = state_from_record(current)
    assert qualify_editable_checkpoint(graph).eligible
    assert not graph.sources
    if accepted:
        assert current.id != base.id
        assert [(edge.id, edge.to_node) for edge in graph.edges] == [("next_edge", "first")]
    else:
        assert current.id == base.id
        assert graph == state_from_record(base)
    with service._engine.connect() as conn:
        history = conn.scalars(
            select(composition_states_table.c.id)
            .where(composition_states_table.c.session_id == str(session_id))
            .order_by(composition_states_table.c.version)
        ).all()
    assert history == ([str(base.id), str(current.id)] if accepted else [str(base.id)])
    terminal = asyncio.run(service.get_authoritative_composition_proposal(session_id=session_id, proposal_id=proposal.id))
    assert terminal.row.status == ("committed" if accepted else "rejected")
    events = [event for event in asyncio.run(service.list_proposal_events(session_id)) if event.proposal_id == proposal.id]
    assert [event.event_type for event in events] == ["proposal.created", "proposal.accepted" if accepted else "proposal.rejected"]
