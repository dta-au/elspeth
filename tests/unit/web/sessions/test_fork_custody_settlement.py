"""Fork blob custody through staging, copy, rewrite, settlement, and projection."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import select, update
from sqlalchemy.pool import StaticPool
from structlog.testing import capture_logs

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.web.blobs.protocol import BlobForkWriteFence
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.fork_custody import _value_references_parent_blob
from elspeth.web.sessions.models import blobs_table, composition_states_table, sessions_table
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    CompositionValidationError,
    OperationReceiptClaimed,
    OperationReceiptTakenOver,
    SessionForkParentAuthority,
    SessionForkSettlementCommand,
)
from elspeth.web.sessions.routes.sessions import _rewrite_fork_state_blob_custody
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.session_fences import create_blob_under_fence, get_blob_under_fence
from tests.unit.web._sync_asgi_client import SyncASGITestClient
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness
from tests.unit.web.sessions.test_fork import _make_fork_app

_PRE_STAGING_TEXT = "retains parent blob custody the fork rewriter does not model"
_SETTLEMENT_TEXT = "Fork settlement state retains parent blob custody"


@pytest.fixture()
def engine():
    engine = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    return engine


def _service_for(engine) -> SessionServiceImpl:
    return FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test.fork-custody"))


async def _claim_fork(service: SessionServiceImpl, parent_id: UUID, *, operation_id: str | None = None) -> SessionForkParentAuthority:
    parent_context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=parent_id,
            operation_kind=SessionOperationKind.SESSION_FORK,
            owner_instance_id=service._owner_instance_id,
            lease_seconds=service._session_operation_lease_seconds,
        )
    )
    claimed = await service.reserve_operation_receipt(
        session_id=parent_id,
        operation_id=operation_id or str(uuid4()),
        kind="session_fork",
        request_hash="a" * 64,
        actor="composer_route",
        lease_seconds=service._session_operation_lease_seconds,
        session_operation_context=parent_context,
    )
    assert type(claimed) in {OperationReceiptClaimed, OperationReceiptTakenOver}
    return SessionForkParentAuthority(parent_context=parent_context, receipt_fence=claimed.fence)


def _stale_report(entries: list[dict[str, object]]) -> dict[str, object]:
    return {"schema_version": 2, "entries": entries}


def _entry(path: str, value: str) -> dict[str, object]:
    return {"path": path, "value": value, "category": "source", "provenance": "picked"}


async def _parent_blob_refs(blob_service: BlobServiceImpl, parent_id: UUID) -> frozenset[str]:
    """Exactly what the route builds: every parent blob row id and path, ANY status."""
    return frozenset(
        ref
        for parent_blob in await blob_service.list_blobs(parent_id, limit=None)
        for ref in (str(parent_blob.id), parent_blob.storage_path)
    )


async def _stage_copy_rewrite(
    service: SessionServiceImpl,
    blob_service: BlobServiceImpl,
    *,
    parent_id: UUID,
    fork_message_id: UUID,
    data_dir: Path,
):
    """Run the route's pre-settlement chain with the route's own argument shapes."""
    parent_authority = await _claim_fork(service, parent_id, operation_id=str(uuid4()))
    staged = await service.fork_session(parent_authority, fork_message_id=fork_message_id, new_message_content="edited")
    assert staged.state is not None

    async def checkpoint() -> None:
        return None

    # Blob copy is bound to the receipt inside the parent authority pair.
    receipt_fence = parent_authority.receipt_fence
    source_blobs = {
        entry.source_blob_id: await blob_service.get_blob(entry.source_blob_id, session_operation_context=parent_authority.parent_context)
        for entry in staged.blob_plan
    }
    blob_map = await blob_service.copy_blobs_for_fork(
        parent_id,
        staged.session.id,
        staged.blob_plan,
        BlobForkWriteFence(
            source_session_id=parent_id,
            target_session_id=staged.session.id,
            operation_id=receipt_fence.operation_id,
            lease_token=receipt_fence.lease_token,
            attempt=receipt_fence.attempt,
        ),
        checkpoint=checkpoint,
    )
    source_blob_path_map = {source_blobs[source_id].storage_path: copied for source_id, copied in blob_map.items()}
    rewritten = _rewrite_fork_state_blob_custody(
        staged.state,
        blob_map,
        source_blob_path_map,
        parent_blob_refs=await _parent_blob_refs(blob_service, parent_id),
        data_dir=data_dir,
        parent_session_id=parent_id,
        child_session_id=staged.session.id,
    )
    return staged, blob_map, rewritten


def _settlement_command(staged, rewritten: CompositionStateData | None) -> SessionForkSettlementCommand:
    return SessionForkSettlementCommand(
        authority=staged.authority,
        expected_current_state_id=staged.state.id,
        edited_message_id=staged.messages[-1].id,
        rewritten_state_id=uuid4() if rewritten is not None else None,
        rewritten_state=rewritten,
        response_hash="b" * 64,
        actor="composer_route",
    )


# --- T1: the incident shape, end to end through settlement -------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["blob", "sink", "unchanged", "disclosure_only"])
async def test_fork_validation_marker_tracks_content(engine, tmp_path: Path, shape: str, record_property) -> None:
    service = _service_for(engine)
    blob_service = BlobServiceImpl(engine, tmp_path / "blobs")
    parent = await service.create_session("alice", "Parent", "local")
    sources = {}
    outputs = []
    if shape == "blob":
        blob = await create_blob_under_fence(service, blob_service, parent.id, "cases.csv", b"a,b\n1,2\n", "text/csv")
        sources = {
            "data": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"blob_ref": str(blob.id), "path": blob.storage_path},
                "on_validation_failure": "quarantine",
            }
        }
    if shape == "sink":
        outputs = [
            {
                "name": "out",
                "plugin": "csv",
                "options": {"path": str(tmp_path / "outputs" / str(parent.id) / "out.csv")},
                "on_write_failure": "discard",
            }
        ]
    composer_meta = {"validation_lane": "strict"}
    if shape == "disclosure_only":
        composer_meta["implicit_decisions"] = _stale_report([_entry("source.path", "stale")])
    state = await service.save_composition_state(
        parent.id,
        CompositionStateData(
            sources=sources,
            nodes=[],
            edges=[],
            outputs=outputs,
            metadata_={"name": "P", "description": ""},
            is_valid=True,
            composer_meta=composer_meta,
        ),
        provenance="session_seed",
    )
    message = await service.add_message(
        parent.id, "user", "fork here", composition_state_id=state.id, writer_principal="route_user_message"
    )
    staged, _, rewritten = await _stage_copy_rewrite(
        service,
        blob_service,
        parent_id=parent.id,
        fork_message_id=message.id,
        data_dir=tmp_path,
    )
    assert (rewritten is None) == (shape == "unchanged")
    await service.settle_fork_operation_receipt(_settlement_command(staged, rewritten))
    child = await service.get_current_state(staged.session.id)
    assert child is not None
    with engine.begin() as conn:
        row = conn.execute(select(composition_states_table).where(composition_states_table.c.id == str(child.id))).one()
    parent_content = [deep_thaw(v) for v in (state.sources, state.nodes, state.edges, state.outputs, state.metadata_)]
    child_content = [deep_thaw(v) for v in (child.sources, child.nodes, child.edges, child.outputs, child.metadata_)]
    delta = [
        name
        for name, before, after in zip(("sources", "nodes", "edges", "outputs", "metadata"), parent_content, child_content, strict=True)
        if before != after
    ]
    parent_meta, child_meta = deep_thaw(state.composer_meta), deep_thaw(child.composer_meta)
    record_property(
        "fork_evidence",
        json.dumps(
            {
                "shape": shape,
                "version": child.version,
                "provenance": row.provenance,
                "is_valid": child.is_valid,
                "validation_lane": child_meta["validation_lane"],
                "content_delta": delta,
                "implicit_decisions_changed": parent_meta.get("implicit_decisions") != child_meta.get("implicit_decisions"),
                "validation_errors_changed": state.validation_errors != child.validation_errors,
            }
        ),
    )
    assert child.version == 1
    assert row.provenance == "session_fork"
    assert child.is_valid is True
    baseline = await service.get_last_validated_state(child.session_id, through_version=1, exclude_version=0)
    if shape in {"blob", "sink"}:
        assert delta == (["sources"] if shape == "blob" else ["outputs"])
        assert child_meta["validation_lane"] == "authoring_only"
        assert baseline is None
    else:
        assert delta == []
        assert child_meta["validation_lane"] == "strict"
        assert baseline is not None and baseline.id == child.id


@pytest.mark.asyncio
async def test_incident_shaped_fork_settles_and_child_names_only_its_own_blob(engine, tmp_path: Path) -> None:
    """elspeth-f478b01787 on the production chain. The parent's state carries a
    stale ``implicit_decisions`` report naming its blob three ways (bare id,
    ``blob:`` sentinel, raw storage path). Before the fix the staged child kept
    that report verbatim and settlement rejected it with
    the incident's exact error AFTER staging had committed. Now the child must
    SETTLE through the same verifier, its persisted state must reference no
    parent identity by the verifier's own predicate, and its re-derived report
    must name the child's blob without ever carrying the child's raw path.
    """
    service = _service_for(engine)
    blob_service = BlobServiceImpl(engine, tmp_path / "blobs")
    parent = await service.create_session("alice", "Parent", "local")
    blob = await create_blob_under_fence(service, blob_service, parent.id, "cases.csv", b"a,b\n1,2\n", "text/csv")
    state = await service.save_composition_state(
        parent.id,
        CompositionStateData(
            sources={
                "data": {
                    "plugin": "csv",
                    "on_success": "rows",
                    "options": {"blob_ref": str(blob.id), "path": blob.storage_path},
                    "on_validation_failure": "quarantine",
                }
            },
            metadata_={"name": "P", "description": ""},
            composer_meta={
                "validation_lane": "strict",
                "implicit_decisions": _stale_report(
                    [
                        _entry("source.blob_ref", str(blob.id)),
                        _entry("source.path", f"blob:{blob.id}"),
                        _entry("source.file", blob.storage_path),
                    ]
                ),
            },
        ),
        provenance="session_seed",
    )
    message = await service.add_message(
        parent.id,
        "user",
        "fork here",
        composition_state_id=state.id,
        writer_principal="route_user_message",
    )

    staged, blob_map, rewritten = await _stage_copy_rewrite(
        service,
        blob_service,
        parent_id=parent.id,
        fork_message_id=message.id,
        data_dir=tmp_path,
    )
    assert len(blob_map) == 1
    child_blob = blob_map[blob.id]
    assert rewritten is not None

    settled = await service.settle_fork_operation_receipt(_settlement_command(staged, rewritten))
    assert settled.archived_at is None

    child_state = await service.get_current_state(staged.session.id)
    assert child_state is not None
    forbidden = frozenset({str(blob.id), blob.storage_path})
    # Judged by the settlement verifier's own predicate over the PERSISTED child
    # state, both custody-bearing columns.
    assert not _value_references_parent_blob(deep_thaw(child_state.composer_meta), forbidden)
    assert not _value_references_parent_blob(deep_thaw(child_state.sources), forbidden)
    report = deep_thaw(child_state.composer_meta)["implicit_decisions"]
    values = [entry["value"] for entry in report["entries"]]
    assert str(child_blob.id) in values, values
    # A blob_ref-bearing source records its path as the sentinel, never the
    # filesystem value, so the child's raw path must not have entered the report.
    assert child_blob.storage_path not in values, values
    # The parent's strict verdict did not validate the child's rewritten source.
    assert deep_thaw(child_state.composer_meta)["validation_lane"] == "authoring_only"


# --- T3: the settlement verifier sees mapping KEYS -----------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("key_shape", ["id", "sentinel", "storage_path"])
async def test_settlement_rejects_rewritten_state_keyed_by_parent_blob(engine, tmp_path: Path, key_shape: str, record_property) -> None:
    """A parent blob id, ``blob:`` sentinel or raw storage path used as a dict
    KEY inside ``composer_meta`` names the parent exactly as a value does
    (red-team B2 on ee1ae108b: it crossed both guards and was served on a 200).
    The rewriter would now refuse this shape itself, so the payload is handed
    straight to settlement -- the settlement authority
    must reject it on its own, through the real plan and cohort checks.
    """
    service = _service_for(engine)
    blob_service = BlobServiceImpl(engine, tmp_path / "blobs")
    parent = await service.create_session("alice", "Parent", "local")
    blob = await create_blob_under_fence(service, blob_service, parent.id, "cases.csv", b"a,b\n1,2\n", "text/csv")
    state = await service.save_composition_state(
        parent.id,
        CompositionStateData(
            sources={
                "data": {
                    "plugin": "csv",
                    "on_success": "rows",
                    "options": {"blob_ref": str(blob.id), "path": blob.storage_path},
                    "on_validation_failure": "quarantine",
                }
            },
            metadata_={"name": "P", "description": ""},
            is_valid=True,
            composer_meta={"validation_lane": "strict"},
        ),
        provenance="session_seed",
    )
    message = await service.add_message(
        parent.id,
        "user",
        "fork here",
        composition_state_id=state.id,
        writer_principal="route_user_message",
    )
    staged, _blob_map, rewritten = await _stage_copy_rewrite(
        service,
        blob_service,
        parent_id=parent.id,
        fork_message_id=message.id,
        data_dir=tmp_path,
    )
    assert rewritten is not None
    key = {
        "id": str(blob.id),
        "sentinel": f"blob:{blob.id}",
        "storage_path": blob.storage_path,
    }[key_shape]
    # Sources are the rewriter's own (child-bound) output; only the KEY names
    # the parent, so nothing but key inspection can reject this payload.
    keyed_state = CompositionStateData(
        sources=rewritten.sources,
        nodes=rewritten.nodes,
        edges=rewritten.edges,
        outputs=rewritten.outputs,
        metadata_=rewritten.metadata_,
        composer_meta={"notes_by_blob": {key: "note"}},
    )

    with pytest.raises(AuditIntegrityError, match=_SETTLEMENT_TEXT):
        await service.settle_fork_operation_receipt(_settlement_command(staged, keyed_state))

    assert (await service.get_session(staged.session.id)).archived_at is not None
    retained = await service.get_current_state(staged.session.id)
    assert retained == staged.state
    assert retained.version == 1
    assert retained.is_valid is True
    assert retained.composer_meta["validation_lane"] == "strict"
    assert retained.sources == state.sources
    with engine.begin() as conn:
        row = conn.execute(select(composition_states_table).where(composition_states_table.c.id == str(retained.id))).one()
    assert row.provenance == "session_fork"
    record_property(
        "failed_settlement_evidence",
        json.dumps(
            {
                "version": retained.version,
                "provenance": row.provenance,
                "is_valid": retained.is_valid,
                "validation_lane": retained.composer_meta["validation_lane"],
                "archived": True,
                "staged_row_unchanged": retained == staged.state,
            }
        ),
    )


# --- Child state served without raw storage paths ------------------------------


def _wire_state_projection(app) -> None:
    """The catalog wiring ``GET /state`` needs (as the sibling route tests do)."""
    from elspeth.web.dependencies import create_catalog_service
    from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
    from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry

    catalog = create_catalog_service()
    app.state.catalog_service = catalog
    app.state.operator_profile_registry = MagicMock(spec=OperatorProfileRegistry)
    app.state.plugin_snapshot_factory = lambda _user: PluginAvailabilitySnapshot.for_trained_operator(catalog)


@pytest.mark.asyncio
async def test_fork_child_serves_no_raw_storage_path(tmp_path: Path) -> None:
    """Fork then GET state and versions; neither body may expose raw blob paths."""
    app, service, blob_service = _make_fork_app(tmp_path)
    _wire_state_projection(app)
    parent = await service.create_session("alice", "Parent", "local")
    parent_blob = await create_blob_under_fence(service, blob_service, parent.id, "orders.csv", b"id,name\n1,Ada\n", "text/csv")
    live_options = {"path": parent_blob.storage_path, "schema": {"mode": "observed"}}
    state_data = CompositionStateData(
        sources={"orders": {"plugin": "csv", "on_success": "out", "options": dict(live_options), "on_validation_failure": "discard"}},
        nodes=[],
        edges=[],
        outputs=[],
        metadata_={"name": "Freeform", "description": ""},
        is_valid=True,
        composer_meta={
            "implicit_decisions": _stale_report([_entry("source.path", parent_blob.storage_path)]),
        },
    )
    state = await service.save_composition_state(parent.id, state_data, provenance="session_seed")
    fork_message = await service.add_message(
        parent.id,
        "user",
        "fork",
        composition_state_id=state.id,
        writer_principal="route_user_message",
    )
    client = SyncASGITestClient(app)

    response = client.post(
        f"/api/sessions/{parent.id}/fork",
        json={"operation_id": str(uuid4()), "from_message_id": str(fork_message.id), "new_message_content": "edited"},
    )
    assert response.status_code == 201, response.text
    child_id = UUID(response.json()["session_id"])
    child_blobs = await blob_service.list_blobs(child_id, limit=None)
    assert len(child_blobs) == 1
    child_raw_path = child_blobs[0].storage_path
    assert child_raw_path != parent_blob.storage_path

    for path in (f"/api/sessions/{child_id}/state", f"/api/sessions/{child_id}/state/versions"):
        projected = client.get(path)
        assert projected.status_code == 200, (path, projected.text)
        assert parent_blob.storage_path not in projected.text, path
        assert child_raw_path not in projected.text, path
        assert str(parent_blob.id) not in projected.text, path
    body = client.get(f"/api/sessions/{child_id}/state").json()
    # The report SURVIVED re-derivation (not suppressed) and names the child.
    report_values = [entry["value"] for entry in body["composer_meta"]["implicit_decisions"]["entries"]]
    assert report_values, "implicit_decisions must be re-derived, not dropped"
    assert str(child_blobs[0].id) in " ".join(str(value) for value in report_values)


# --- T4: unrewritable parent custody is refused BEFORE any child row exists -----


@pytest.mark.parametrize(
    "carrier",
    ["unknown_meta_value", "top_level_meta_key", "validation_errors", "validation_errors_embedded", "metadata", "metadata_embedded"],
)
@pytest.mark.asyncio
async def test_unrewritable_parent_custody_refuses_the_fork_before_any_child_row_exists(tmp_path: Path, carrier: str) -> None:
    """Round-two systems finding B. The route commits the staged child inside
    ``fork_session`` BEFORE the rewriter runs, so the rewrite-boundary backstop
    could only make the "unknown key retains parent custody" failure observable
    -- the orphaned, archived child it was invented to prevent was created
    regardless (ee1ae108b's "no orphan child" claim was false). Custody that no
    rewriter can rebase -- a ``composer_meta`` key outside the two the rewriter
    models, whether the reference sits in its VALUE or is the top-level KEY
    itself (round-two red-team F1), free text in ``validation_errors``, or the
    ``metadata`` column (name and description, no rewriter either) -- is now
    detected inside the staging transaction before ``sessions`` is written.
    The non-ready blob keeps this outside the fork plan, so only the all-rows
    forbidden set can see it. Driven through the real route: 500, the key named
    in the last-resort record, settlement never entered, and NO child session
    row for this parent.
    """
    app, service, blob_service = _make_fork_app(tmp_path)
    parent = await service.create_session("alice", "Parent", "local")
    ready_blob = await create_blob_under_fence(service, blob_service, parent.id, "orders.csv", b"id\n1\n", "text/csv")
    pending_blob = await create_blob_under_fence(service, blob_service, parent.id, "late.csv", b"id\n2\n", "text/csv")
    with service._engine.begin() as conn:
        conn.execute(update(blobs_table).where(blobs_table.c.id == str(pending_blob.id)).values(status="pending"))
    assert (await get_blob_under_fence(service, blob_service, parent.id, pending_blob.id)).status == "pending"
    composer_meta = {
        "unknown_meta_value": {"some_future_subsystem": {"remembered_blob": str(pending_blob.id)}},
        "top_level_meta_key": {str(pending_blob.id): {"note": "x"}},
    }.get(carrier)
    # The free-text carriers are matched by SUBSTRING (round-two red-team sign-off
    # S1): a real validator message or description embeds the path in a sentence,
    # a shape whole-string equality can never see.
    validation_errors = {
        "validation_errors": [CompositionValidationError(message=pending_blob.storage_path, error_code=None, component=None)],
        "validation_errors_embedded": [
            CompositionValidationError(message=f"source file not found: {pending_blob.storage_path}", error_code=None, component=None)
        ],
    }.get(carrier)
    description = {
        "metadata": pending_blob.storage_path,
        "metadata_embedded": f"built from {pending_blob.storage_path} on Tuesday",
    }.get(carrier, "")
    expected_name = {
        "unknown_meta_value": "'some_future_subsystem'",
        "top_level_meta_key": f"'{pending_blob.id}'",
        "validation_errors": "validation_errors",
        "validation_errors_embedded": "validation_errors",
        "metadata": "metadata",
        "metadata_embedded": "metadata",
    }[carrier]
    state = await service.save_composition_state(
        parent.id,
        CompositionStateData(
            sources={
                "orders": {
                    "plugin": "csv",
                    "on_success": "rows",
                    "options": {"blob_ref": str(ready_blob.id), "path": ready_blob.storage_path},
                    "on_validation_failure": "quarantine",
                }
            },
            metadata_={"name": "Parent pipeline", "description": description},
            is_valid=validation_errors is None,
            validation_errors=validation_errors,
            composer_meta=composer_meta,
        ),
        provenance="session_seed",
    )
    message = await service.add_message(
        parent.id,
        "user",
        "fork here",
        composition_state_id=state.id,
        writer_principal="route_user_message",
    )
    settle_calls: list[SessionForkSettlementCommand] = []
    original_settle = service.settle_fork_operation_receipt

    async def _spy_settle(command: SessionForkSettlementCommand):
        settle_calls.append(command)
        return await original_settle(command)

    client = SyncASGITestClient(app, raise_server_exceptions=False)
    with patch.object(service, "settle_fork_operation_receipt", new=_spy_settle), capture_logs() as cap_logs:
        response = client.post(
            f"/api/sessions/{parent.id}/fork",
            json={"operation_id": str(uuid4()), "from_message_id": str(message.id), "new_message_content": "edited"},
        )

    assert response.status_code == 500
    assert response.json()["detail"]["failure_code"] == "integrity_error"
    assert settle_calls == [], "settlement must not be entered when custody detection refuses the fork"
    records = [entry for entry in cap_logs if entry.get("event") == "session.fork_rewrite_integrity_error"]
    assert len(records) == 1, [entry.get("event") for entry in cap_logs]
    message_text = records[0]["message"]
    assert expected_name in message_text
    assert _PRE_STAGING_TEXT in message_text
    assert _SETTLEMENT_TEXT not in message_text
    assert records[0]["child_session_id"] is None
    with service._engine.begin() as conn:
        child_rows = conn.execute(select(sessions_table.c.id).where(sessions_table.c.forked_from_session_id == str(parent.id))).all()
    assert child_rows == [], "the refused fork must not leave an archived child session behind"


# --- T5: validation_errors is inside the settlement verifier's payload ----------


@pytest.mark.parametrize("entry_shape", ["exact", "embedded"])
@pytest.mark.asyncio
async def test_settlement_rejects_a_rewritten_state_whose_validation_errors_retain_a_parent_path(
    engine, tmp_path: Path, entry_shape: str
) -> None:
    """Round-two systems finding C. ``validation_errors`` is persisted, copied
    verbatim into the child and served on GET /state, yet the settlement payload
    was built from six columns that did not include it -- the only served state
    column outside every custody walker. The rewriter now refuses this shape
    itself, so the payload is handed straight to settlement: the verifier must
    reject it through its own plan and cohort checks.
    """
    service = _service_for(engine)
    blob_service = BlobServiceImpl(engine, tmp_path / "blobs")
    parent = await service.create_session("alice", "Parent", "local")
    blob = await create_blob_under_fence(service, blob_service, parent.id, "cases.csv", b"a,b\n1,2\n", "text/csv")
    state = await service.save_composition_state(
        parent.id,
        CompositionStateData(
            sources={
                "data": {
                    "plugin": "csv",
                    "on_success": "rows",
                    "options": {"blob_ref": str(blob.id), "path": blob.storage_path},
                    "on_validation_failure": "quarantine",
                }
            },
            metadata_={"name": "P", "description": ""},
        ),
        provenance="session_seed",
    )
    message = await service.add_message(
        parent.id, "user", "fork here", composition_state_id=state.id, writer_principal="route_user_message"
    )
    staged, _blob_map, rewritten = await _stage_copy_rewrite(
        service, blob_service, parent_id=parent.id, fork_message_id=message.id, data_dir=tmp_path
    )
    assert rewritten is not None
    tainted = CompositionStateData(
        sources=rewritten.sources,
        nodes=rewritten.nodes,
        edges=rewritten.edges,
        outputs=rewritten.outputs,
        metadata_=rewritten.metadata_,
        is_valid=False,
        validation_errors=[
            CompositionValidationError(
                message=blob.storage_path if entry_shape == "exact" else f"source file not found: {blob.storage_path}",
                error_code=None,
                component=None,
            )
        ],
        composer_meta=rewritten.composer_meta,
    )

    with pytest.raises(AuditIntegrityError, match=_SETTLEMENT_TEXT):
        await service.settle_fork_operation_receipt(_settlement_command(staged, tainted))


@pytest.mark.parametrize("entry_shape", ["exact", "embedded"])
@pytest.mark.asyncio
async def test_settlement_rejects_a_staged_state_whose_validation_errors_retain_a_parent_path(
    engine, tmp_path: Path, entry_shape: str
) -> None:
    """The second settlement arm: no rewritten state, so the verifier reads the
    staged row itself. The parent binds no blob (empty plan) but owns a pending
    one, the child stages clean, and the staged row is then corrupted in place
    to carry that blob's raw path in ``validation_errors`` -- settlement must
    still refuse, because the verifier is the whole-payload authority.
    """
    service = _service_for(engine)
    blob_service = BlobServiceImpl(engine, tmp_path / "blobs")
    parent = await service.create_session("alice", "Parent", "local")
    pending_blob = await create_blob_under_fence(service, blob_service, parent.id, "late.csv", b"a\n1\n", "text/csv")
    with engine.begin() as conn:
        conn.execute(update(blobs_table).where(blobs_table.c.id == str(pending_blob.id)).values(status="pending"))
    state = await service.save_composition_state(
        parent.id,
        CompositionStateData(sources={}, metadata_={"name": "P", "description": ""}),
        provenance="session_seed",
    )
    message = await service.add_message(
        parent.id, "user", "fork here", composition_state_id=state.id, writer_principal="route_user_message"
    )
    parent_authority = await _claim_fork(service, parent.id, operation_id=str(uuid4()))
    staged = await service.fork_session(parent_authority, fork_message_id=message.id, new_message_content="edited")
    assert staged.state is not None and staged.blob_plan == ()
    with engine.begin() as conn:
        conn.execute(
            update(composition_states_table)
            .where(composition_states_table.c.id == str(staged.state.id))
            .values(
                is_valid=False,
                validation_errors=[
                    {
                        "message": pending_blob.storage_path
                        if entry_shape == "exact"
                        else f"source file not found: {pending_blob.storage_path}",
                        "error_code": None,
                        "component": None,
                    }
                ],
            )
        )

    with pytest.raises(AuditIntegrityError, match=_SETTLEMENT_TEXT):
        await service.settle_fork_operation_receipt(_settlement_command(staged, None))


# --- T6: the fork plan row never reaches GET /messages ------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("rewrite", [False, True], ids=["staged", "rewritten"])
async def test_settlement_does_not_activate_an_unreadable_graph(engine, rewrite: bool) -> None:
    service = _service_for(engine)
    parent = await service.create_session("alice", "Parent", "local")
    state = await service.save_composition_state(
        parent.id,
        CompositionStateData(sources={}, metadata_={"name": "Draft", "description": ""}),
        provenance="session_seed",
    )
    message = await service.add_message(
        parent.id, "user", "fork here", composition_state_id=state.id, writer_principal="route_user_message"
    )
    authority = await _claim_fork(service, parent.id, operation_id=str(uuid4()))
    staged = await service.fork_session(authority, fork_message_id=message.id, new_message_content="edited")
    assert staged.state is not None and staged.blob_plan == ()
    malformed_edges = {"_version": 1, "data": {}}
    rewritten = None
    if rewrite:
        rewritten = CompositionStateData(sources={}, edges={}, metadata_=staged.state.metadata_)
    else:
        with engine.begin() as conn:
            conn.execute(
                update(composition_states_table).where(composition_states_table.c.id == str(staged.state.id)).values(edges=malformed_edges)
            )

    reason = "Saved composition state cannot be copied" if rewrite else "Saved composition state cannot be restored"
    with pytest.raises(AuditIntegrityError, match=reason):
        await service.settle_fork_operation_receipt(_settlement_command(staged, rewritten))

    assert (await service.get_session(staged.session.id)).archived_at is not None
    with engine.connect() as conn:
        assert conn.execute(
            select(composition_states_table.c.edges).where(composition_states_table.c.id == str(staged.state.id))
        ).scalar_one() == (None if rewrite else malformed_edges)


@pytest.mark.asyncio
async def test_fork_refuses_a_checkpoint_without_saved_metadata(engine) -> None:
    """A parent checkpoint with no saved metadata cannot be restored, so fork staging refuses to copy it."""
    service = _service_for(engine)
    parent = await service.create_session("alice", "Parent", "local")
    state = await service.save_composition_state(
        parent.id,
        CompositionStateData(sources={}, metadata_={"name": "Draft", "description": ""}),
        provenance="session_seed",
    )
    message = await service.add_message(
        parent.id, "user", "fork here", composition_state_id=state.id, writer_principal="route_user_message"
    )
    with engine.begin() as conn:
        conn.execute(update(composition_states_table).where(composition_states_table.c.id == str(state.id)).values(metadata_=None))
    authority = await _claim_fork(service, parent.id, operation_id=str(uuid4()))

    with pytest.raises(AuditIntegrityError, match="Saved composition state cannot be restored"):
        await service.fork_session(authority, fork_message_id=message.id, new_message_content="edited")

    with engine.connect() as conn:
        assert [row.id for row in conn.execute(select(sessions_table.c.id))] == [str(parent.id)]


@pytest.mark.asyncio
async def test_forked_child_messages_never_serve_the_parent_blob_plan_row(tmp_path: Path) -> None:
    """Round-two systems finding D. The settlement verifier reads the frozen fork
    plan from a ``role="audit"`` row in the CHILD's transcript, and that row
    names the parent's blob ids by design (``_fork_blob_plan_content``). So "no
    parent identity in the child" is true of ``composition_states`` only, and
    the transcript projection's unconditional audit-row exclusion is the sole
    thing between that row and the wire. Nothing pinned it. Every opt-in view
    of GET /messages on a forked child must omit it.
    """
    app, service, blob_service = _make_fork_app(tmp_path)
    parent = await service.create_session("alice", "Parent", "local")
    blob = await create_blob_under_fence(service, blob_service, parent.id, "orders.csv", b"id\n1\n", "text/csv")
    state = await service.save_composition_state(
        parent.id,
        CompositionStateData(
            sources={
                "orders": {
                    "plugin": "csv",
                    "on_success": "rows",
                    "options": {"blob_ref": str(blob.id), "path": blob.storage_path},
                    "on_validation_failure": "quarantine",
                }
            },
            metadata_={"name": "Parent pipeline", "description": ""},
        ),
        provenance="session_seed",
    )
    fork_message = await service.add_message(
        parent.id, "user", "fork", composition_state_id=state.id, writer_principal="route_user_message"
    )
    client = SyncASGITestClient(app)
    response = client.post(
        f"/api/sessions/{parent.id}/fork",
        json={"operation_id": str(uuid4()), "from_message_id": str(fork_message.id), "new_message_content": "edited"},
    )
    assert response.status_code == 201, response.text
    child_id = UUID(response.json()["session_id"])
    stored = await service.get_messages(child_id, limit=None)
    assert any(item.role == "audit" and str(blob.id) in item.content for item in stored), "fixture: the plan row must exist in the child"

    for query in (
        "",
        "?include_tool_rows=true",
        "?include_llm_audit=true",
        "?include_raw_content=true",
        "?include_tool_rows=true&include_llm_audit=true",
    ):
        served = client.get(f"/api/sessions/{child_id}/messages{query}")
        assert served.status_code == 200, (query, served.text)
        assert str(blob.id) not in served.text, query
        assert blob.storage_path not in served.text, query
        assert all(item["role"] != "audit" for item in served.json()), query
