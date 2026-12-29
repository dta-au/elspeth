"""Phase 8 Sub-task 7c (telemetry-backfill: phase-6) — route-level
counter emit at ``GET /api/sessions/{session_id}/state/yaml``.

The route inserts a ``composer_completion_events_table`` audit row
with ``event_type="export_yaml"`` and, AFTER the engine.begin() block
exits cleanly, emits ``composer.session.completed_total`` with
``completion_verb="export_yaml"``.

Tests:
- Happy path: successful export emits exactly one counter increment
  AND the audit row is present in the DB (superset rule contract).
- Negative path: when the runtime preflight fails and the route
  returns 409 BEFORE the audit insert, the counter stays at zero
  (audit primacy: no audit row → no counter increment).

Q10 isolation: every test gets a fresh app + fresh telemetry container
via ``_make_app``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, create_autospec, patch
from uuid import UUID

import pytest
import structlog
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.pool import StaticPool

from elspeth.contracts.secrets import DeferredSecretValueValidation
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.auth.middleware import get_current_user
from elspeth.web.auth.models import UserIdentity
from elspeth.web.config import WebSettings
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.schemas import ValidationError, ValidationReadiness, ValidationResult
from elspeth.web.middleware.rate_limit import ComposerRateLimiter
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry
from elspeth.web.secrets.service import ScopedSecretResolver, WebSecretService
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import composer_completion_events_table
from elspeth.web.sessions.protocol import (
    CompositionStateData,
    CompositionStateProvenance,
    CompositionStateRecord,
)
from elspeth.web.sessions.routes import create_session_router
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import _FakeCounter, build_sessions_telemetry, observed_value
from tests.fixtures.identities import ensure_test_identity, wire_test_pipeline_user_authority
from tests.helpers.secret_audit import recorded_scoped_secret_accesses
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness


def _ready_readiness() -> ValidationReadiness:
    return ValidationReadiness(authoring_valid=True, execution_ready=True, completion_ready=True, blockers=[])


def _blocked_readiness() -> ValidationReadiness:
    return ValidationReadiness(authoring_valid=False, execution_ready=False, completion_ready=False, blockers=[])


def _assert_one_deferred_scope(received: list[object]) -> None:
    """YAML export runs its preflight once, with a resolver-free deferral scope.

    The stubs record what they receive and the test body checks it after the
    response, because a stub that raises inside the route would surface only
    as a 500 the authority-failure tests already expect.
    """
    assert len(received) == 1
    assert isinstance(received[0], DeferredSecretValueValidation)


def _make_app_with_telemetry(tmp_path: Path) -> tuple[FastAPI, SessionServiceImpl]:
    """Build a FastAPI app exposing the session routes plus a fresh
    ``sessions_telemetry`` container on ``app.state``.

    Mirrors ``tests/unit/web/sessions/test_routes.py::_make_app`` but
    additionally sets ``app.state.sessions_telemetry`` so the
    ``export_yaml`` emit at routes.py reads a non-None container.
    A future refactor MAY unify the two factories — for now the
    duplication is small and self-contained.
    """
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    telemetry = build_sessions_telemetry()
    service = FencedSessionServiceHarness(
        engine,
        telemetry=telemetry,
        log=structlog.get_logger("test.phase8.subtask7c"),
    )

    app = FastAPI()

    identity = UserIdentity(user_id="alice", username="alice")

    async def mock_user() -> UserIdentity:
        return identity

    app.dependency_overrides[get_current_user] = mock_user
    app.state.session_service = service
    app.state.session_engine = engine
    # Phase 8 Sub-task 7c — the route emits via
    # ``request.app.state.sessions_telemetry``.
    app.state.sessions_telemetry = telemetry
    app.state.settings = WebSettings(
        data_dir=tmp_path,
        composer_max_composition_turns=15,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=10,
        composer_timeout_seconds=85.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=b"\x00" * 32,
    )
    wire_test_pipeline_user_authority(app, identity_id="alice", engine=engine)
    app.state.composer_service = None
    app.state.rate_limiter = ComposerRateLimiter(limit=100)
    app.state.composer_progress_registry = None
    # A user without secrets. The export reads the names of the user's secrets.
    empty_secret_service = create_autospec(WebSecretService, instance=True)
    empty_secret_service.list_refs.return_value = []
    app.state.scoped_secret_resolver = ScopedSecretResolver(
        empty_secret_service,
        auth_provider_type=app.state.settings.auth_provider,
        secret_recorder_factory=recorded_scoped_secret_accesses,
    )
    app.state.execution_service = None
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    app.state.catalog_service = catalog
    app.state.operator_profile_registry = MagicMock(spec=OperatorProfileRegistry)
    app.state.plugin_snapshot_factory = lambda _user: snapshot

    app.include_router(create_session_router())
    return app, service


def _csv_state() -> CompositionStateData:
    return CompositionStateData(
        source={
            "plugin": "csv",
            "on_success": "out",
            "options": {"path": "/data.csv"},
            "on_validation_failure": "quarantine",
        },
        outputs=[
            {
                "name": "out",
                "plugin": "csv",
                "options": {"path": "outputs/out.csv", "schema": {"mode": "observed"}},
                "on_write_failure": "discard",
            }
        ],
        metadata_={"name": "Test Pipeline", "description": ""},
        is_valid=False,
    )


async def _save_composition_state(
    service: SessionServiceImpl,
    session_id: UUID,
    state: CompositionStateData,
    *,
    provenance: CompositionStateProvenance,
) -> CompositionStateRecord:
    context = await service._run_sync(
        lambda: service.session_operation_authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    try:
        return await service.save_composition_state(
            session_id,
            state,
            provenance=provenance,
            session_operation_context=context,
        )
    finally:
        await service._run_sync(service.session_operation_authority.release, context)


@pytest.mark.asyncio
async def test_export_yaml_authority_failure_returns_no_yaml_and_emits_no_counter(tmp_path: Path) -> None:
    app, service = _make_app_with_telemetry(tmp_path)
    telemetry = app.state.sessions_telemetry
    client = TestClient(app, raise_server_exceptions=False)
    session = await service.create_session("alice", "Pipeline", "local")
    await _save_composition_state(service, session.id, _csv_state(), provenance="session_seed")

    deferred_scopes: list[object] = []

    async def _pass_preflight(  # type: ignore[no-untyped-def]
        state,
        *,
        settings,
        secret_service,
        user_id,
        session_id,
        plugin_snapshot,
        profile_registry,
        catalog,
        deferred_secret_values,
        blob_get_content=None,
    ):
        del state, settings, secret_service, user_id, session_id, plugin_snapshot, profile_registry, catalog, blob_get_content
        deferred_scopes.append(deferred_secret_values)
        return ValidationResult(is_valid=True, checks=[], errors=[], readiness=_ready_readiness())

    with (
        patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight),
        patch.object(type(service.session_operation_authority), "mutate", side_effect=RuntimeError("audit unavailable")),
    ):
        response = client.get(f"/api/sessions/{session.id}/state/yaml")

    _assert_one_deferred_scope(deferred_scopes)
    assert response.status_code == 500
    assert "yaml" not in response.text
    assert observed_value(telemetry.session_completed_total) == 0
    with app.state.session_engine.connect() as conn:
        rows = conn.execute(select(composer_completion_events_table)).all()
    assert rows == []


@pytest.mark.asyncio
async def test_export_yaml_taken_over_authority_returns_no_yaml_and_emits_no_counter(tmp_path: Path) -> None:
    app, service = _make_app_with_telemetry(tmp_path)
    telemetry = app.state.sessions_telemetry
    client = TestClient(app, raise_server_exceptions=False)
    session = await service.create_session("alice", "Pipeline", "local")
    await _save_composition_state(service, session.id, _csv_state(), provenance="session_seed")

    deferred_scopes: list[object] = []

    async def _pass_preflight(  # type: ignore[no-untyped-def]
        state,
        *,
        settings,
        secret_service,
        user_id,
        session_id,
        plugin_snapshot,
        profile_registry,
        catalog,
        deferred_secret_values,
        blob_get_content=None,
    ):
        del state, settings, secret_service, user_id, session_id, plugin_snapshot, profile_registry, catalog, blob_get_content
        deferred_scopes.append(deferred_secret_values)
        return ValidationResult(is_valid=True, checks=[], errors=[], readiness=_ready_readiness())

    authority = service.session_operation_authority
    authority_type = type(authority)
    original_mutate = authority_type.mutate

    def take_over_before_mutation(self, context, mutation):  # type: ignore[no-untyped-def]
        self.release(context)
        successor = self.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.BLOB_READ,
            owner_instance_id="yaml-export-successor",
            lease_seconds=30,
        )
        try:
            return original_mutate(self, context, mutation)
        finally:
            self.release(successor)

    with (
        patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight),
        patch.object(authority_type, "mutate", take_over_before_mutation),
    ):
        response = client.get(f"/api/sessions/{session.id}/state/yaml")

    _assert_one_deferred_scope(deferred_scopes)
    assert response.status_code == 500
    assert "yaml" not in response.text
    assert observed_value(telemetry.session_completed_total) == 0
    with app.state.session_engine.connect() as conn:
        assert conn.execute(select(composer_completion_events_table)).all() == []


@pytest.mark.asyncio
async def test_export_yaml_records_authored_state_while_newer_state_waits_for_lease_release(tmp_path: Path) -> None:
    app, service = _make_app_with_telemetry(tmp_path)
    client = TestClient(app)
    session = await service.create_session("alice", "Pipeline", "local")
    await _save_composition_state(service, session.id, _csv_state(), provenance="session_seed")
    authored = await service.get_current_state(session.id)
    assert authored is not None

    contender_queued = False
    superseding_state = None
    deferred_scopes: list[object] = []

    async def _queue_contender_after_preflight(  # type: ignore[no-untyped-def]
        state,
        *,
        settings,
        secret_service,
        user_id,
        session_id,
        plugin_snapshot,
        profile_registry,
        catalog,
        deferred_secret_values,
        blob_get_content=None,
    ):
        nonlocal contender_queued
        del state, settings, secret_service, user_id, session_id, plugin_snapshot, profile_registry, catalog, blob_get_content
        deferred_scopes.append(deferred_secret_values)
        contender_queued = True
        return ValidationResult(is_valid=True, checks=[], errors=[], readiness=_ready_readiness())

    original_close = SessionOperationLease.close

    async def _release_then_run_contender(lease: SessionOperationLease) -> None:
        nonlocal superseding_state
        await original_close(lease)
        if contender_queued:
            superseding_state = await _save_composition_state(
                service,
                session.id,
                _csv_state(),
                provenance="tool_call",
            )

    with (
        patch(
            "elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state",
            side_effect=_queue_contender_after_preflight,
        ),
        patch.object(SessionOperationLease, "close", _release_then_run_contender),
    ):
        response = client.get(f"/api/sessions/{session.id}/state/yaml")

    _assert_one_deferred_scope(deferred_scopes)
    assert response.status_code == 200, response.text
    assert superseding_state is not None
    current = await service.get_current_state(session.id)
    assert current is not None
    assert current.id == superseding_state.id
    with app.state.session_engine.connect() as conn:
        rows = conn.execute(select(composer_completion_events_table)).all()
    assert len(rows) == 1
    assert rows[0].composition_state_id == str(authored.id)
    assert rows[0].event_type == "export_yaml"


@pytest.mark.asyncio
async def test_export_yaml_route_emits_completion_counter(tmp_path: Path) -> None:
    """Successful ``GET /state/yaml`` writes the export_yaml audit row
    AND increments ``composer.session.completed_total`` exactly once
    with ``completion_verb="export_yaml"``.
    """
    app, service = _make_app_with_telemetry(tmp_path)
    telemetry = app.state.sessions_telemetry
    client = TestClient(app)

    session = await service.create_session("alice", "Pipeline", "local")
    await _save_composition_state(
        service,
        session.id,
        _csv_state(),
        provenance="session_seed",
    )

    deferred_scopes: list[object] = []

    async def _pass_preflight(  # type: ignore[no-untyped-def]
        state,
        *,
        settings,
        secret_service,
        user_id,
        session_id,
        plugin_snapshot,
        profile_registry,
        catalog,
        deferred_secret_values,
        blob_get_content=None,
    ):
        del state, settings, secret_service, user_id, session_id, plugin_snapshot, profile_registry, catalog, blob_get_content
        deferred_scopes.append(deferred_secret_values)
        return ValidationResult(is_valid=True, checks=[], errors=[], readiness=_ready_readiness())

    # Baseline.
    assert observed_value(telemetry.session_completed_total) == 0

    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_pass_preflight):
        resp = client.get(f"/api/sessions/{session.id}/state/yaml")

    _assert_one_deferred_scope(deferred_scopes)
    assert resp.status_code == 200, resp.text

    # Counter incremented exactly once with the DB-vocabulary verb.
    assert observed_value(telemetry.session_completed_total) == 1
    counter = telemetry.session_completed_total
    assert isinstance(counter, _FakeCounter)
    assert counter.calls == [
        (1, {"completion_verb": "export_yaml"}, None),
    ]

    # Audit row IS in the DB (the counter aggregates over THIS row).
    engine = app.state.session_engine
    with engine.connect() as conn:
        rows = conn.execute(
            select(composer_completion_events_table).where(
                composer_completion_events_table.c.session_id == str(session.id),
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].event_type == "export_yaml"
    assert rows[0].actor == "alice"


@pytest.mark.asyncio
async def test_export_yaml_route_runtime_preflight_failure_does_not_emit(tmp_path: Path) -> None:
    """When runtime preflight returns ``is_valid=False`` the route raises
    409 BEFORE the audit insert runs. The counter MUST stay at zero —
    no audit row was written, so the superset rule forbids a counter
    tick. (This is the audit-primacy structural guarantee at the
    route layer: the preflight gate sits BEFORE engine.begin(), so a
    failed preflight skips both the audit row AND the counter.)
    """
    app, service = _make_app_with_telemetry(tmp_path)
    telemetry = app.state.sessions_telemetry
    client = TestClient(app)

    session = await service.create_session("alice", "Pipeline", "local")
    await _save_composition_state(
        service,
        session.id,
        _csv_state(),
        provenance="session_seed",
    )

    deferred_scopes: list[object] = []

    async def _fail_preflight(  # type: ignore[no-untyped-def]
        state,
        *,
        settings,
        secret_service,
        user_id,
        session_id,
        plugin_snapshot,
        profile_registry,
        catalog,
        deferred_secret_values,
        blob_get_content=None,
    ):
        del state, settings, secret_service, user_id, session_id, plugin_snapshot, profile_registry, catalog, blob_get_content
        deferred_scopes.append(deferred_secret_values)
        return ValidationResult(
            is_valid=False,
            checks=[],
            errors=[
                ValidationError(
                    component_id="src",
                    component_type="source",
                    message="simulated preflight failure",
                    suggestion=None,
                    error_code=None,
                )
            ],
            readiness=_blocked_readiness(),
        )

    with patch("elspeth.web.sessions.routes.composer.state._runtime_preflight_for_state", side_effect=_fail_preflight):
        resp = client.get(f"/api/sessions/{session.id}/state/yaml")

    _assert_one_deferred_scope(deferred_scopes)
    assert resp.status_code == 409, resp.text

    # No audit row → no counter increment.
    assert observed_value(telemetry.session_completed_total) == 0
    engine = app.state.session_engine
    with engine.connect() as conn:
        rows = conn.execute(
            select(composer_completion_events_table).where(
                composer_completion_events_table.c.session_id == str(session.id),
            )
        ).all()
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_export_yaml_route_missing_session_does_not_emit(tmp_path: Path) -> None:
    """A GET against a non-existent session returns 404 without
    touching the audit row OR the counter. Belt-and-braces case for
    audit primacy on the 'no session, no audit row' branch.
    """
    app, _service = _make_app_with_telemetry(tmp_path)
    telemetry = app.state.sessions_telemetry
    client = TestClient(app)

    bogus_session_id = "00000000-0000-0000-0000-000000000000"
    resp = client.get(f"/api/sessions/{bogus_session_id}/state/yaml")

    assert resp.status_code in {403, 404}, resp.text
    assert observed_value(telemetry.session_completed_total) == 0
