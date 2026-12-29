"""Milestones agree with diff baselines without changing receipt responses."""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest
from pydantic import create_model
from sqlalchemy import update

from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.composer_metadata import ComposerMetadata
from elspeth.web.sessions.models import composition_states_table
from elspeth.web.sessions.operation_receipts import operation_receipt_response_hash
from elspeth.web.sessions.protocol import CompositionStateData, CompositionStateRecord
from elspeth.web.sessions.routes._helpers import _state_response
from elspeth.web.sessions.schemas import CompositionStateResponse
from elspeth.web.sessions.state_envelope import envelope_state_column
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.sessions.test_routes import _make_app, _save_test_composition_state


def _checkpoint(
    *,
    is_valid: bool,
    composer_meta: ComposerMetadata | None = None,
    name: str = "Untitled Pipeline",
) -> CompositionStateData:
    draft = CompositionState(nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(name=name), version=1).to_dict()
    return CompositionStateData(
        sources=draft["sources"],
        nodes=draft["nodes"],
        edges=draft["edges"],
        outputs=draft["outputs"],
        metadata_=draft["metadata"],
        is_valid=is_valid,
        composer_meta=composer_meta,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("meta", [None, {}, {"validation_lane": "strict"}, {"validation_lane": "authoring_only"}])
async def test_milestone_agrees_with_baseline_and_versions(tmp_path: Path, valid, meta) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Milestones", "local")
    row = await _save_test_composition_state(
        service, session.id, _checkpoint(is_valid=valid, composer_meta=meta), provenance="session_seed"
    )
    expected = valid and (meta is None or "validation_lane" not in meta or meta["validation_lane"] == "strict")
    baseline = await service.get_last_validated_state(session.id, through_version=1, exclude_version=2)
    assert (baseline is not None) is expected
    response = SyncASGITestClient(app).get(f"/api/sessions/{session.id}/state/versions")
    assert response.status_code == 200
    wire = response.json()[0]
    assert "is_milestone" in wire
    assert wire["is_milestone"] is expected
    assert importlib.util.find_spec("elspeth.web.sessions.validation_milestone") is not None
    from elspeth.web.sessions.validation_milestone import is_validation_milestone

    assert is_validation_milestone(row) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize(
    "damage",
    [
        {"validation_lane": "unknown"},
        {"validation_lane": 7},
        {"repair_turns_used": []},
        {"repair_turns_used": True},
        {"repair_turns_used": 3},
        {"repair_turns_used": -1},
        {"repair_turns_used": "1"},
        {"repair_turns_used": 1.0},
        {"implicit_decisions": {"schema_version": 2, "entries": [{"value": 1}]}},
        {"implicit_decisions": {"schema_version": 2.0, "entries": []}},
        {"ingress": {}},
        {"ingress": {"text_sha256": "a" * 64, "foreign_compartment_ids": [], "additional": 0}},
        {"chat_ingress_inputs": [{}]},
        {"shared_import": {}},
        {"library_fork": {}},
        {"completion_gates": []},
    ],
)
async def test_metadata_damage_keeps_previous_milestone_readable(tmp_path: Path, valid: bool, damage: object) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "History", "local")
    healthy: ComposerMetadata = {"repair_turns_used": 2, "validation_lane": "strict"}
    earlier = await _save_test_composition_state(
        service, session.id, _checkpoint(is_valid=True, composer_meta=healthy), provenance="session_seed"
    )
    head = await _save_test_composition_state(service, session.id, _checkpoint(is_valid=valid), provenance="session_seed")
    with app.state.session_engine.begin() as conn:
        conn.execute(
            update(composition_states_table)
            .where(composition_states_table.c.id == str(head.id))
            .values(composer_meta=envelope_state_column(damage))
        )
    baseline = await service.get_last_validated_state(session.id, through_version=2, exclude_version=3)
    assert baseline is not None and baseline.id == earlier.id
    response = SyncASGITestClient(app).get(f"/api/sessions/{session.id}/state/versions")
    assert response.status_code == 200
    first, last = response.json()
    assert first["composer_meta"] == healthy and first["is_milestone"] is True
    assert last["id"] == str(head.id) and last["error_type"] == "composition_state_unavailable"
    assert "composer_meta" not in last


@pytest.mark.asyncio
async def test_baseline_excludes_the_requested_revision_and_obeys_the_upper_bound(tmp_path: Path) -> None:
    _, service = _make_app(tmp_path)
    session = await service.create_session("alice", "History", "local")
    data = _checkpoint(is_valid=True)
    first, second, third = [await _save_test_composition_state(service, session.id, data, provenance="session_seed") for _ in range(3)]
    assert third.version == 3
    baseline = await service.get_last_validated_state(session.id, through_version=second.version, exclude_version=second.version)
    assert baseline is not None and baseline.id == first.id


@pytest.mark.asyncio
async def test_baseline_pages_past_non_milestones(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "History", "local")
    first = await _save_test_composition_state(service, session.id, _checkpoint(is_valid=True), provenance="session_seed")
    for _ in range(101):
        await _save_test_composition_state(
            service,
            session.id,
            _checkpoint(is_valid=True, composer_meta={"validation_lane": "authoring_only"}),
            provenance="session_seed",
        )
    baseline = await service.get_last_validated_state(session.id, through_version=102, exclude_version=103)
    assert baseline is not None and baseline.id == first.id
    response = SyncASGITestClient(app).get(f"/api/sessions/{session.id}/state/versions?limit=200")
    assert response.status_code == 200
    assert "is_milestone" in response.json()[0]
    assert [row["version"] for row in response.json() if row["is_milestone"]] == [baseline.version]


@pytest.mark.asyncio
async def test_newest_window_preserves_ascending_api_contract(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Long history", "local")
    for version in range(1, 56):
        await _save_test_composition_state(
            service,
            session.id,
            _checkpoint(is_valid=True, composer_meta={"validation_lane": "strict" if version == 54 else "authoring_only"}),
            provenance="session_seed",
        )
    client = SyncASGITestClient(app)
    default = client.get(f"/api/sessions/{session.id}/state/versions")
    assert default.status_code == 200
    assert [row["version"] for row in default.json()] == list(range(1, 51))
    head = client.get(f"/api/sessions/{session.id}/state/head")
    assert head.status_code == 200
    offset = max(0, head.json()["version"] - 50)
    newest = client.get(f"/api/sessions/{session.id}/state/versions?limit=50&offset={offset}")
    assert newest.status_code == 200
    assert [row["version"] for row in newest.json()] == list(range(6, 56))
    assert "is_milestone" in newest.json()[-2]
    assert newest.json()[-2]["is_milestone"] is True


def fixed_receipt_record() -> CompositionStateRecord:
    return CompositionStateRecord(
        id=UUID("00000000-0000-4000-8000-000000000001"),
        session_id=UUID("00000000-0000-4000-8000-000000000002"),
        version=3,
        nodes=None,
        edges=None,
        outputs=None,
        metadata_=None,
        is_valid=True,
        validation_errors=None,
        created_at=datetime(2026, 11, 14, tzinfo=UTC),
        derived_from_state_id=None,
        composer_meta={"validation_lane": "strict"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("meta", [None, {"validation_lane": "strict"}, {"validation_lane": "authoring_only"}])
async def test_revert_carries_saved_verdict_without_revalidation(tmp_path: Path, meta) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Revert carry", "local")
    # An empty graph would fail fresh validation; revert copies its stored verdict.
    prior = await _save_test_composition_state(
        service, session.id, _checkpoint(is_valid=True, composer_meta=meta, name="Saved draft"), provenance="session_seed"
    )
    head = await _save_test_composition_state(
        service, session.id, _checkpoint(is_valid=False, name="Current draft"), provenance="session_seed"
    )
    client = SyncASGITestClient(app)
    endpoint = f"/api/sessions/{session.id}/state/revert"
    request = {"operation_id": "00000000-0000-4000-8000-000000000003", "state_id": str(prior.id)}
    with (
        patch.object(
            CompositionState, "validate", side_effect=AssertionError("revert revalidated the saved graph")
        ) as authoring_validation,
        patch(
            "elspeth.web.sessions.routes._helpers._runtime_preflight_for_state",
            side_effect=AssertionError("revert ran runtime preflight"),
        ) as runtime_preflight,
    ):
        response = client.post(endpoint, json=request)
        assert response.status_code == 200, response.text
        replay = client.post(endpoint, json=request)
    authoring_validation.assert_not_called()
    runtime_preflight.assert_not_called()

    assert replay.status_code == 200, replay.text
    assert replay.json() == response.json()
    assert [version.version for version in await service.get_state_versions(session.id)] == [1, 2, 3]
    copied = await service.get_current_state(session.id)
    assert copied is not None
    assert copied.version == head.version + 1
    assert copied.derived_from_state_id == prior.id
    assert copied.is_valid is True
    assert copied.composer_meta == prior.composer_meta
    assert (copied.sources, copied.nodes, copied.edges, copied.outputs, copied.metadata_) == (
        prior.sources,
        prior.nodes,
        prior.edges,
        prior.outputs,
        prior.metadata_,
    )


def test_revert_receipt_hash_stays_in_original_response_domain() -> None:
    response = _state_response(fixed_receipt_record())
    digest = operation_receipt_response_hash(response)
    assert response.declared_order.sources == []
    assert response.declared_order.branches == {}
    assert digest == "65e023c13b13485def98cf52b88961e407c9fb6e800191a6480b895bd37f3d5a"
    widened = create_model("WidenedReceiptControl", __base__=CompositionStateResponse, is_milestone=(bool, True))
    assert operation_receipt_response_hash(widened(**response.model_dump())) != digest
    assert "is_milestone" not in response.model_dump()
