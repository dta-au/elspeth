"""Revert consumes a qualified checkpoint and abandons the fenced head intact."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import null, select, text, update

from elspeth.web.composer.state import EdgeSpec, PipelineMetadata, SourceSpec
from elspeth.web.sessions.graph_recovery import CompositionStateHead, checkpoint_data, empty_recovery_state, read_editable_checkpoint
from elspeth.web.sessions.models import composition_states_table, session_operation_receipts_table
from elspeth.web.sessions.operation_receipts import operation_receipt_response_hash
from elspeth.web.sessions.protocol import CompositionStateRecord, StoredGraphIntegrityError
from elspeth.web.sessions.schemas import CompositionStateResponse, RevertStateRequest
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.state_envelope import envelope_state_column
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.sessions.test_routes import _close_app_session_engines as _close_app_session_engines
from tests.unit.web.sessions.test_routes import _install_stored_review_handlers, _make_app, _save_test_composition_state

pytestmark = pytest.mark.asyncio


async def _seed(tmp_path: Path) -> tuple[TestClient, SessionServiceImpl, CompositionStateRecord, CompositionStateRecord]:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Pipeline", "local")
    # This is an editable draft even though its downstream consumer does not exist yet.
    draft = replace(
        empty_recovery_state(),
        sources={"input": SourceSpec("csv", "unfinished", {}, "discard")},
        metadata=PipelineMetadata(name="Earlier"),
    )
    target = await _save_test_composition_state(service, session.id, checkpoint_data(draft), provenance="session_seed")
    current = replace(empty_recovery_state(), metadata=PipelineMetadata(name="Later"))
    head = await _save_test_composition_state(service, session.id, checkpoint_data(current), provenance="session_seed")
    return TestClient(app), service, target, head


def _damage(service: SessionServiceImpl, state_id: UUID, damage: str) -> None:
    statement = update(composition_states_table).where(composition_states_table.c.id == str(state_id))
    with service._engine.begin() as conn:
        if damage == "invalid-json":
            # Exercise the SQLAlchemy JSON result processor, before envelope handling.
            result = conn.execute(text("UPDATE composition_states SET nodes = 'not-json' WHERE id = :id"), {"id": str(state_id)})
        elif damage == "bad-envelope":
            result = conn.execute(statement.values(nodes={"_version": True, "data": []}))
        elif damage == "bad-composer-meta":
            result = conn.execute(statement.values(composer_meta={"_version": True, "data": {}}))
        elif damage == "bad-gates":
            result = conn.execute(statement.values(composer_meta=envelope_state_column({"completion_gates": {"schema_version": 1}})))
        elif damage == "list-metadata":
            result = conn.execute(statement.values(composer_meta=envelope_state_column([])))
        elif damage == "bad-reviews":
            draft = replace(
                empty_recovery_state(),
                sources={"input": SourceSpec("csv", "unfinished", {"interpretation_requirements": [{}]}, "discard")},
            )
            result = conn.execute(statement.values(sources=envelope_state_column(draft.to_dict()["sources"])))
        elif damage == "missing-metadata":
            result = conn.execute(statement.values(metadata_=null()))
        elif damage == "dangling-edge":
            broken = replace(empty_recovery_state(), edges=(EdgeSpec("e", "missing", "gone", "on_success", None),))
            result = conn.execute(statement.values(edges=envelope_state_column(broken.to_dict()["edges"])))
        else:
            raise AssertionError(damage)
        assert result.rowcount == 1


def _history(service: SessionServiceImpl) -> list[dict[str, object]]:
    # Preserve the original SQLite text even for versions the JSON reader cannot materialize.
    with service._engine.connect() as conn:
        return [dict(row) for row in conn.execute(text("SELECT * FROM composition_states ORDER BY version")).mappings()]


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("damage", ["invalid-json", "bad-reviews", "list-metadata"])
async def test_unavailable_head_offers_only_a_usable_target(tmp_path: Path, empty: bool, damage: str) -> None:
    client, service, target, head = await _seed(tmp_path)
    if empty:
        _damage(service, target.id, "bad-gates" if damage == "invalid-json" else damage)
    _damage(service, head.id, damage)
    before = _history(service)
    response = client.get(f"/api/sessions/{head.session_id}/state")
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == {
        "error_type": "composition_state_unavailable",
        "detail": "This saved graph cannot be opened. Revert to a usable checkpoint or start an empty draft. Your session history will be kept.",
        "state_id": str(head.id),
        "version": head.version,
        "revert_target": "empty" if empty else {"state_id": str(target.id), "version": target.version},
    }
    assert _history(service) == before
    request = {
        "operation_id": str(uuid4()),
        "expected_current_state_id": str(head.id),
        "state_id": "empty" if empty else str(target.id),
    }
    restored = client.post(f"/api/sessions/{head.session_id}/state/revert", json=request)
    assert restored.status_code == 200, restored.text
    assert _history(service)[:-1] == before
    refreshed = client.get(f"/api/sessions/{head.session_id}/state")
    assert refreshed.status_code == 200 and refreshed.json()["version"] == head.version + 1


@pytest.mark.parametrize("damage", ["invalid-json", "bad-envelope", "missing-metadata", "dangling-edge", "empty", "uncopyable"])
async def test_revert_appends_once_and_identifies_abandoned_head(tmp_path: Path, damage: str) -> None:
    client, service, target, head = await _seed(tmp_path)
    empty = damage in {"empty", "uncopyable"}
    if damage == "uncopyable":
        _damage(service, target.id, "bad-composer-meta")
        # Graph-only recovery can use this draft, but a full-row revert cannot.
        with service._engine.connect() as conn:
            assert read_editable_checkpoint(conn, head.session_id, target.id).metadata.name == "Earlier"
    elif empty:
        _damage(service, target.id, "dangling-edge")
    _damage(service, head.id, "invalid-json" if empty else damage)
    before = _history(service)
    url = f"/api/sessions/{head.session_id}/state/revert"
    request = {"operation_id": str(uuid4()), "state_id": "empty" if empty else str(target.id)}
    response = client.post(url, json=request)
    assert response.status_code == 200, response.text
    restored = CompositionStateResponse.model_validate_json(response.content)
    assert restored.session_id == str(head.session_id)
    assert restored.version == 3
    assert restored.id not in {str(target.id), str(head.id)}
    assert restored.derived_from_state_id == (None if empty else str(target.id))
    assert restored.is_valid is False

    replay = client.post(url, json=request)
    assert replay.status_code == 200
    assert replay.json() == response.json()
    if empty:
        changed = client.post(url, json={**request, "state_id": restored.id})
        assert changed.status_code == 409
        assert "different request" in changed.text

    after = _history(service)
    assert after[:-1] == before
    assert after[-1]["id"] == restored.id
    assert after[-1]["derived_from_state_id"] == restored.derived_from_state_id
    with service._engine.connect() as conn:
        actual = read_editable_checkpoint(conn, head.session_id, UUID(restored.id))
        expected = empty_recovery_state() if empty else read_editable_checkpoint(conn, head.session_id, target.id)
        assert checkpoint_data(actual) == checkpoint_data(expected)
        receipt = conn.execute(select(session_operation_receipts_table)).one()
        assert (receipt.session_id, receipt.operation_id) == (str(head.session_id), request["operation_id"])
        assert (receipt.kind, receipt.status, receipt.result_state_id) == ("state_revert", "completed", restored.id)
        assert receipt.response_hash == operation_receipt_response_hash(restored)
    (notice,) = await service.get_messages(head.session_id, limit=None)
    assert notice.role == "system"
    assert str(head.id) in notice.content
    assert "version 2" in notice.content.lower()
    assert ("empty" if empty else "version 1") in notice.content.lower()


@pytest.mark.parametrize(
    ("case", "status"),
    [("dangling-edge", 409), ("bad-envelope", 409), ("bad-gates", 409), ("missing", 404), ("empty", 409)],
)
async def test_revert_refuses_unavailable_target_before_reservation(tmp_path: Path, case: str, status: int) -> None:
    client, service, target, head = await _seed(tmp_path)
    _install_stored_review_handlers(client.app, tmp_path)
    _damage(service, head.id, "invalid-json")
    state_id = str(target.id)
    if case == "empty":
        # A qualified older draft still exists behind the undecodable head.
        state_id = "empty"
    elif case == "missing":
        state_id = str(uuid4())
    else:
        _damage(service, target.id, case)
    before = _history(service)
    response = client.post(f"/api/sessions/{head.session_id}/state/revert", json={"operation_id": str(uuid4()), "state_id": state_id})
    assert response.status_code == status, response.text
    if case == "dangling-edge":
        assert "edge_unknown_node" in response.text
    if case in {"bad-envelope", "bad-gates"}:
        assert response.json()["detail"] == {
            "error_type": "composition_state_unavailable",
            "detail": StoredGraphIntegrityError.public_detail,
            "state_id": str(target.id),
            "version": target.version,
            "revert_target": "empty",
        }
    assert _history(service) == before
    assert not await service.get_messages(head.session_id, limit=None)
    with service._engine.connect() as conn:
        assert conn.execute(select(session_operation_receipts_table)).first() is None


async def test_latest_revert_target_is_scoped_prior_and_copyable(tmp_path: Path) -> None:
    _, service, target, head = await _seed(tmp_path)
    other = await service.create_session("alice", "Other", "local")
    data = checkpoint_data(empty_recovery_state())
    await _save_test_composition_state(service, other.id, data, provenance="session_seed")
    boundary = await _save_test_composition_state(service, head.session_id, data, provenance="session_seed")
    await _save_test_composition_state(service, head.session_id, data, provenance="session_seed")
    assert await service.latest_revert_target(head.session_id, before_version=boundary.version) == CompositionStateHead(
        head.id, head.version
    )
    _damage(service, head.id, "bad-gates")
    assert await service.latest_revert_target(head.session_id, before_version=boundary.version) == CompositionStateHead(
        target.id, target.version
    )
    _damage(service, target.id, "invalid-json")
    assert await service.latest_revert_target(head.session_id, before_version=boundary.version) is None


@pytest.mark.parametrize("empty", [False, True])
async def test_confirmed_revert_fences_ui_observation_but_replays_prior_success(tmp_path: Path, empty: bool) -> None:
    client, service, target, head = await _seed(tmp_path)
    _damage(service, head.id, "invalid-json")
    if empty:
        _damage(service, target.id, "bad-gates")
    url = f"/api/sessions/{head.session_id}/state/revert"
    request = {"operation_id": str(uuid4()), "state_id": "empty" if empty else str(target.id), "expected_current_state_id": str(head.id)}
    first = client.post(url, json=request)
    assert first.status_code == 200, first.text
    before = _history(service)
    replay = client.post(url, json=request)
    assert replay.status_code == 200
    assert replay.json() == first.json()
    changed = client.post(url, json={**request, "expected_current_state_id": first.json()["id"]})
    assert changed.status_code == 409 and "different request" in changed.text
    stale = client.post(url, json={**request, "operation_id": str(uuid4())})
    assert stale.status_code == 409
    assert _history(service) == before
    assert len(await service.get_messages(head.session_id, limit=None)) == 1
    with service._engine.connect() as conn:
        assert conn.execute(select(session_operation_receipts_table.c.operation_id)).scalars().all() == [request["operation_id"]]


async def test_ordinary_revert_keeps_its_receipt_request_shape(tmp_path: Path) -> None:
    _, _, target, _ = await _seed(tmp_path)
    request = RevertStateRequest(operation_id=str(uuid4()), state_id=target.id)
    assert request.model_dump(mode="json", exclude={"operation_id"}) == {"state_id": str(target.id)}
    guarded = RevertStateRequest(operation_id=request.operation_id, state_id=target.id, expected_current_state_id=None)
    assert guarded.model_dump(mode="json", exclude={"operation_id"}) == {"state_id": str(target.id), "expected_current_state_id": None}


@pytest.mark.parametrize("field", ["expected_current_state_id", "expected_current_state_version"])
async def test_revert_writer_fences_each_head_scalar(tmp_path: Path, field: str) -> None:
    client, service, target, head = await _seed(tmp_path)
    before = _history(service)
    write = service.revert_state_for_operation_receipt

    async def stale_write(*args, **kwargs):
        assert kwargs["expected_current_state_id"] == head.id
        assert kwargs["expected_current_state_version"] == head.version
        # Deliver one stale observation to the real transaction, leaving its peer correct.
        kwargs[field] = target.id if field == "expected_current_state_id" else target.version
        return await write(*args, **kwargs)

    request = {"operation_id": str(uuid4()), "state_id": str(target.id)}
    with patch.object(service, "revert_state_for_operation_receipt", side_effect=stale_write) as invoked:
        response = client.post(f"/api/sessions/{head.session_id}/state/revert", json=request)
        invoked.assert_awaited_once()
    assert response.status_code == 409
    assert _history(service) == before
    assert not await service.get_messages(head.session_id, limit=None)
    with service._engine.connect() as conn:
        receipt = conn.execute(select(session_operation_receipts_table)).one()
        assert receipt.operation_id == request["operation_id"]
        assert (receipt.status, receipt.failure_code, receipt.result_state_id) == ("failed", "stale_conflict", None)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"state_id": None},
        {"state_id": "EMPTY"},
        {"state_id": "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"},
        {"state_id": "empty", "expected_current_state_id": None},
        {"state_id": "empty", "expected_current_state_id": "empty"},
        {"state_id": "empty", "expected_current_state_id": "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"},
    ],
)
async def test_revert_empty_requires_explicit_literal(tmp_path: Path, fields: dict[str, object]) -> None:
    client, service, target, head = await _seed(tmp_path)
    _damage(service, target.id, "dangling-edge")
    _damage(service, head.id, "bad-envelope")
    before = _history(service)
    response = client.post(f"/api/sessions/{head.session_id}/state/revert", json={"operation_id": str(uuid4()), **fields})
    assert response.status_code == 422
    assert _history(service) == before
    with service._engine.connect() as conn:
        assert conn.execute(select(session_operation_receipts_table)).first() is None


async def test_empty_revert_refuses_a_session_without_history(tmp_path: Path) -> None:
    app, service = _make_app(tmp_path)
    session = await service.create_session("alice", "Pipeline", "local")
    request = {"operation_id": str(uuid4()), "state_id": "empty"}
    response = TestClient(app).post(f"/api/sessions/{session.id}/state/revert", json=request)
    assert response.status_code == 409
    assert not _history(service)
    assert not await service.get_messages(session.id, limit=None)
    with service._engine.connect() as conn:
        assert conn.execute(select(session_operation_receipts_table)).first() is None


async def test_empty_revert_replays_peer_commit_after_absent_receipt_probe(tmp_path: Path) -> None:
    client, service, target, head = await _seed(tmp_path)
    _damage(service, target.id, "dangling-edge")
    _damage(service, head.id, "invalid-json")
    url = f"/api/sessions/{head.session_id}/state/revert"
    request = {"operation_id": str(uuid4()), "state_id": "empty"}
    read_receipt = service.get_operation_receipt
    first_probe = True
    committed: list[dict[str, object]] = []

    async def commit_peer_after_read(*args, **kwargs):
        nonlocal first_probe
        observed = await read_receipt(*args, **kwargs)
        if first_probe:
            first_probe = False
            assert observed is None
            # Commit the identical request while the first caller still holds
            # its absent observation, before it checks for eligible versions.
            async with AsyncClient(transport=ASGITransport(app=client.app), base_url="http://test") as peer:
                response = await peer.post(url, json=request)
            assert response.status_code == 200, response.text
            committed.append(response.json())
        return observed

    with patch.object(service, "get_operation_receipt", side_effect=commit_peer_after_read):
        replay = client.post(url, json=request)
    (original,) = committed
    assert replay.status_code == 200, replay.text
    assert replay.json() == original
    assert [row["version"] for row in _history(service)] == [1, 2, 3]
    assert len(await service.get_messages(head.session_id, limit=None)) == 1


@pytest.mark.parametrize("empty", [False, True], ids=["target-becomes-ineligible", "target-becomes-available"])
async def test_revert_writer_rechecks_target_qualification(tmp_path: Path, empty: bool) -> None:
    client, service, target, head = await _seed(tmp_path)
    write = service.revert_state_for_operation_receipt
    before_write: list[dict[str, object]] = []
    if empty:
        _damage(service, target.id, "dangling-edge")
        _damage(service, head.id, "bad-envelope")

    async def change_after_preflight(*args, **kwargs):
        if empty:
            # Make the old version usable again without changing the observed head.
            with service._engine.begin() as conn:
                statement = update(composition_states_table).where(composition_states_table.c.id == str(target.id))
                assert conn.execute(statement.values(edges=envelope_state_column([]))).rowcount == 1
        else:
            _damage(service, target.id, "dangling-edge")
        before_write.extend(_history(service))
        return await write(*args, **kwargs)

    request = {"operation_id": str(uuid4()), "state_id": "empty" if empty else str(target.id)}
    with patch.object(service, "revert_state_for_operation_receipt", side_effect=change_after_preflight) as invoked:
        response = client.post(f"/api/sessions/{head.session_id}/state/revert", json=request)
        invoked.assert_awaited_once()
    assert response.status_code == 409, response.text
    assert _history(service) == before_write
    assert not await service.get_messages(head.session_id, limit=None)
    with service._engine.connect() as conn:
        receipt = conn.execute(select(session_operation_receipts_table)).one()
        assert receipt.operation_id == request["operation_id"]
        assert (receipt.status, receipt.result_state_id) == ("failed", None)
