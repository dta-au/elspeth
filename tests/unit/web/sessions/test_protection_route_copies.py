from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from elspeth.web.composer import yaml_generator
from elspeth.web.composer.state import CompositionState
from elspeth.web.execution.validation import validate_pipeline_for_trained_operator
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.protocol import CompositionStateData, CompositionStateRecord
from tests.helpers.session_fences import create_blob_under_fence
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.execution.test_content_protection_route import _settings, _state
from tests.unit.web.sessions.test_fork import _make_fork_app
from tests.unit.web.sessions.test_routes import _make_app, _save_test_composition_state


def _state_data(state: CompositionState) -> CompositionStateData:
    document = state.to_dict()
    return CompositionStateData(
        sources=document["sources"],
        nodes=document["nodes"],
        edges=document["edges"],
        outputs=document["outputs"],
        metadata_=document["metadata"],
        is_valid=False,
    )


def _assert_route_refusal(record: CompositionStateRecord, *, tmp_path: Path, session_id: UUID) -> None:
    result = validate_pipeline_for_trained_operator(
        state_from_record(record),
        _settings(tmp_path),
        yaml_generator,
        session_id=str(session_id),
    )
    assert [error.error_code for error in result.errors] == ["content_protection_error_route_shares_output"]


@pytest.mark.asyncio
async def test_reverted_draft_is_refused_by_validation(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    client = SyncASGITestClient(app)
    session = await service.create_session("alice", "Protection route", "local")
    target = await _save_test_composition_state(
        service,
        session.id,
        _state_data(_state(tmp_path, session.id)),
        provenance="session_seed",
    )
    await _save_test_composition_state(
        service,
        session.id,
        CompositionStateData(metadata_={"name": "Later draft", "description": ""}, is_valid=True),
        provenance="session_seed",
    )

    response = client.post(
        f"/api/sessions/{session.id}/state/revert",
        json={"operation_id": str(uuid4()), "state_id": str(target.id)},
    )

    assert response.status_code == 200, response.text
    current = await service.get_current_state(session.id)
    assert current is not None
    _assert_route_refusal(current, tmp_path=tmp_path, session_id=session.id)


@pytest.mark.asyncio
async def test_forked_draft_is_refused_by_validation(tmp_path: Path) -> None:
    app, service, blob_service = _make_fork_app(tmp_path)
    client = SyncASGITestClient(app)
    session = await service.create_session("alice", "Protection route", "local")
    state = _state(tmp_path, session.id)
    blob = await create_blob_under_fence(
        service,
        blob_service,
        session.id,
        "input.csv",
        b"text\nhello\n",
        "text/csv",
    )
    source = state.sources["source"]
    state = replace(
        state,
        sources={
            "source": replace(
                source,
                options={**source.options, "path": blob.storage_path, "blob_ref": str(blob.id)},
            )
        },
    )
    stored = await _save_test_composition_state(service, session.id, _state_data(state), provenance="session_seed")
    message = await service.add_message(
        session.id,
        "user",
        "Review this draft",
        composition_state_id=stored.id,
        writer_principal="route_user_message",
    )

    response = client.post(
        f"/api/sessions/{session.id}/fork",
        json={
            "operation_id": str(uuid4()),
            "from_message_id": str(message.id),
            "new_message_content": "Review this draft again",
        },
    )

    assert response.status_code == 201, response.text
    child_id = UUID(response.json()["session_id"])
    current = await service.get_current_state(child_id)
    assert current is not None
    _assert_route_refusal(current, tmp_path=tmp_path, session_id=child_id)
