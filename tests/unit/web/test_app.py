"""Tests for the FastAPI application factory."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import sys
import threading
import time
import weakref
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, get_origin
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult, MetricsData
from pydantic import SecretBytes, ValidationError
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import CompileError, OperationalError, ProgrammingError
from starlette.requests import Request
from starlette.responses import Response as StarletteResponse
from starlette.routing import Mount, Route, WebSocketRoute
from structlog.testing import capture_logs

import elspeth.web.app as app_module
import elspeth.web.aws_ecs_startup as aws_ecs_startup_module
import elspeth.web.deployment_contract as deployment_contract_module
import elspeth.web.external_state_startup as external_state_startup_module
import elspeth.web.operator_telemetry as operator_telemetry_module
from elspeth import __version__
from elspeth.contracts import RunStatus
from elspeth.contracts.composer_llm_audit import ToolContractDialect
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.contracts.plugin_capabilities import PluginCapability
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.landscape.database import LandscapeDB, SchemaCompatibilityError
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH
from elspeth.plugins.infrastructure.templates import TemplateError
from elspeth.plugins.transforms.llm.templates import PromptTemplate
from elspeth.web import aws_rds_trust as aws_rds_trust_module
from elspeth.web.app import (
    _BodySizeLimitMiddleware,
    _BrowserDocumentHeadersMiddleware,
    _periodic_orphan_cleanup,
    create_app,
    lifespan,
)
from elspeth.web.application_finalizers import ApplicationFinalizerCapability, ApplicationFinalizerKind
from elspeth.web.async_workers import AsyncWorkerAdmissionTimeoutError, run_application_finalizer_in_worker, run_sync_in_worker
from elspeth.web.auth.audit import AuthAuditRecorder
from elspeth.web.auth.providers import get_profile
from elspeth.web.auth.sso import SsoAuthProvider, SsoRuntime
from elspeth.web.aws_ecs_startup import AwsEcsSchemaNotReadyError, AwsEcsStartupContractError
from elspeth.web.composer.boot_probe import ComposerBootConfigError, ComposerProbeRequest
from elspeth.web.composer.pipeline_planner import planner_tool_definitions
from elspeth.web.composer.state import CompositionState, PipelineMetadata, SourceSpec
from elspeth.web.config import _JSON_COLLECTION_FIELDS, WebSettings, settings_from_env
from elspeth.web.coordination.membership_lifecycle import (
    MembershipShutdownOutcome,
    SingleProcessWebInstanceMembership,
    WebInstanceMembership,
)
from elspeth.web.dependencies import get_settings
from elspeth.web.deployment_contract import DeploymentConfigurationError
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.external_state_startup import ExternalStateSchemaNotReadyError
from elspeth.web.process_watchdog_codec import RecoveryReason
from elspeth.web.readiness import (
    READINESS_CHECK_NAMES,
    ReadinessCache,
    ReadinessCheck,
    ReadinessProbeRunner,
    ReadinessReport,
    readiness_report,
)
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import identity_roles_table, runs_table
from elspeth.web.sessions.protocol import (
    LANDSCAPE_RECONCILIATION_COMPLETE_SUFFIX,
    LANDSCAPE_RECONCILIATION_PENDING_SUFFIX,
    CompositionStateData,
    CompositionStateRecord,
    RunRecord,
)
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import _FakeCounter, build_sessions_telemetry, observed_value
from elspeth.web.sso_wiring import SsoWiring
from tests.fixtures.identities import ensure_test_identity
from tests.fixtures.landscape import expire_leader_seat
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.readiness_deadlines import raise_readiness_deadlines
from tests.helpers.session_store_errors import busy_store, sqlite_engine
from tests.helpers.timeline import Timeline
from tests.unit.web._sync_asgi_client import SyncASGITestClient as TestClient

# Bound on a precondition: a worker thread reaching the point a test then
# measures around. The wait returns as soon as the thread arrives, so the
# bound only matters when it never does; in CI a full garbage collection on
# the event-loop thread has delayed arrival by about two seconds.
_WORKER_ENTRY_SECONDS = 30.0


@contextlib.contextmanager
def _lifespan_clients(client: object) -> Iterator[None]:
    with (
        patch("httpx.AsyncClient", return_value=client),
        patch("elspeth.plugins.infrastructure.clients.deadline.GuardedAsyncClient", return_value=client),
    ):
        yield


@pytest.mark.asyncio
async def test_lifespan_provisions_token_only_container_cap_and_audits_once(tmp_path: Path) -> None:
    from elspeth.web.sessions.models import quota_policies_table
    from tests.unit.web.auth.test_audit import _durable_rows, _metadata

    app = create_app(
        _settings(
            tmp_path,
            composer_boot_probe_enabled=False,
            quota_container_tokens_per_day=9000,
            quota_default_tokens_per_day=500,
            quota_default_storage_bytes=1000,
        )
    )
    with _lifespan_clients(_StaticAsyncClient([])):
        async with lifespan(app):
            with app.state.session_engine.connect() as conn:
                (policy,) = conn.execute(select(quota_policies_table).where(quota_policies_table.c.identity_id.is_(None))).all()
            assert (policy.tokens_per_day, policy.storage_bytes, policy.set_by_actor) == (9000, None, "config")
            rows = [row for row in _durable_rows(app.state.settings.get_landscape_url()) if row.event_type == "quota_set"]
            assert len(rows) == 1 and rows[0].identity_id is None
            assert _metadata(rows[0])["policy_id"] == policy.policy_id


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_fails", [False, True])
@pytest.mark.parametrize("phase", ["quota", "share"])
async def test_cancelled_startup_joins_provisioning_worker_before_database_finalizers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_fails: bool, phase: str
) -> None:
    app = create_app(_settings(tmp_path, composer_boot_probe_enabled=False), process_watchdog_factory=OwnedTestProcessWatchdog)
    entered = threading.Event()
    release = threading.Event()
    order: list[str] = []
    worker_error = RuntimeError("provisioning worker failed")
    original_policy = app.state.quota_policy_authority.ensure_container_token_policy
    original_provision = app_module.provision_share_root
    databases: list[LandscapeDB] = []
    original_auth_finalizer = app.state._auth_audit_finalizer
    original_session_finalizer = app.state._session_engine_finalizer

    def block() -> None:
        entered.set()
        if not release.wait(timeout=10):
            raise AssertionError("test did not release provisioning worker")
        order.append("worker")
        if worker_fails:
            raise worker_error

    def blocked_policy(**kwargs: object) -> object:
        block()
        return original_policy(**kwargs)

    def blocked_provision(db: LandscapeDB, parent: PayloadBinding) -> PayloadBinding:
        databases.append(db)
        block()
        return original_provision(db, parent)

    def finalize_auth() -> object:
        order.append("auth")
        return original_auth_finalizer()

    def finalize_session() -> object:
        order.append("sessions")
        return original_session_finalizer()

    if phase == "quota":
        monkeypatch.setattr(app.state.quota_policy_authority, "ensure_container_token_policy", blocked_policy)
    else:
        monkeypatch.setattr(app_module, "provision_share_root", blocked_provision)
    app.state._auth_audit_finalizer = finalize_auth
    app.state._session_engine_finalizer = finalize_session

    async def start() -> None:
        async with lifespan(app):
            raise AssertionError("cancelled startup must not serve")

    task = asyncio.create_task(start())
    try:
        async with asyncio.timeout(5):
            while not entered.is_set():
                await asyncio.sleep(0.01)
        task.cancel("first startup cancellation")
        async with asyncio.timeout(5):
            while not app.state.instance_draining.is_set():
                await asyncio.sleep(0.01)
        task.cancel("second startup cancellation")
        await asyncio.sleep(0.02)
        assert not task.done() and order == []
        if phase == "share":
            assert databases[0].engine.dialect.name == "sqlite"
    finally:
        release.set()
    with pytest.raises(BaseExceptionGroup) as caught:
        await asyncio.wait_for(task, timeout=5)

    def leaves(error: BaseException) -> list[BaseException]:
        if isinstance(error, BaseExceptionGroup):
            return [leaf for child in error.exceptions for leaf in leaves(child)]
        return [error]

    originals = leaves(caught.value)
    cancellations = [error for error in originals if isinstance(error, asyncio.CancelledError)]
    assert [str(error) for error in cancellations] == ["first startup cancellation", "second startup cancellation"]
    assert (worker_error in originals) is worker_fails
    assert order == ["worker", "auth", "sessions"]
    if phase == "share":
        with pytest.raises(RuntimeError, match="Database not initialized"):
            _ = databases[0].engine


class _HermeticMetricExporter(MetricExporter):
    """No-network exporter for app-factory tests that select AWS policy."""

    def export(self, _metrics_data: MetricsData, timeout_millis: float = 10_000, **_kwargs: object) -> MetricExportResult:
        del timeout_millis
        return MetricExportResult.SUCCESS

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        del timeout_millis
        return True

    def shutdown(self, timeout_millis: float = 30_000, **_kwargs: object) -> None:
        del timeout_millis


@pytest.fixture(autouse=True)
def _verified_aws_rds_trust_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the immutable RDS trust-root verification for app-factory tests.

    The image-baked trust bundle at ``aws_rds_trust.AWS_RDS_GLOBAL_BUNDLE_PATH``
    only exists inside the built container, not in the unit-test environment.
    These tests exercise startup validation ordering unrelated to that
    verification, so stub a passing report the same way
    ``tests/unit/web/test_aws_ecs_startup.py::_verified_trust_root`` does; no
    test in this module asserts on the trust-root failure path itself.
    """
    monkeypatch.setattr(
        aws_rds_trust_module,
        "verify_aws_rds_trust_bundle",
        lambda: aws_rds_trust_module.AwsRdsTrustBundleReport(
            path=str(aws_rds_trust_module.AWS_RDS_GLOBAL_BUNDLE_PATH),
            expected_sha256=aws_rds_trust_module.AWS_RDS_GLOBAL_BUNDLE_SHA256,
            actual_sha256=aws_rds_trust_module.AWS_RDS_GLOBAL_BUNDLE_SHA256,
            certificate_count=108,
        ),
    )


def _settings(tmp_path: Path, **overrides) -> WebSettings:
    """Create WebSettings with data_dir pointed at a temp directory."""
    defaults = {
        "data_dir": tmp_path,
        "composer_max_composition_turns": 15,
        "composer_context_max_prompt_tokens": 200_000,
        "composer_max_discovery_turns": 10,
        "composer_timeout_seconds": 85.0,
        "composer_rate_limit_per_minute": 10,
        "shareable_link_signing_key": SecretBytes(b"\x00" * 32),
        "operator_metrics_bearer_token": "operator-metrics-token-for-tests-0001",
    }
    defaults.update(overrides)
    return WebSettings(**defaults)  # type: ignore[arg-type]


def _use_provisioned_landscape(app: FastAPI, monkeypatch: pytest.MonkeyPatch, *, url: str) -> None:
    """Wire the pre-created test schema when a test supplies synthetic deployment settings."""

    def open_test_db(settings: WebSettings, mode: str) -> LandscapeDB:
        assert settings is app.state.settings
        assert mode == app.state.deployment_state_mode
        return LandscapeDB.from_url(url, create_tables=False)

    monkeypatch.setattr(app_module, "open_landscape_db", open_test_db)


def _ensure_test_user(conn: Connection, *, identity_id: str) -> None:
    ensure_test_identity(conn, identity_id=identity_id)
    conn.execute(
        identity_roles_table.insert().values(
            role_id=f"user-{identity_id}",
            identity_id=identity_id,
            role="user",
            granted_by_identity_id=identity_id,
            granted_at=datetime.now(UTC),
        )
    )


def _read_run_after_shutdown(settings: WebSettings, service: SessionServiceImpl, run_id: UUID) -> RunRecord:
    """Read persisted truth with an independent connection after pool shutdown."""
    engine = create_session_engine(settings.get_session_db_url())
    try:
        with engine.begin() as connection:
            row = connection.execute(select(runs_table).where(runs_table.c.id == str(run_id))).one()
        return service._row_to_run_record(row)
    finally:
        engine.dispose()


async def _save_session_seed_state(
    service: SessionServiceImpl,
    session_id: UUID,
) -> CompositionStateRecord:
    """Persist startup-test state under a real live COMPOSE authority."""
    authority = service.session_operation_authority
    context = await service._run_sync(
        lambda: authority.acquire(
            session_id=session_id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
    )
    try:
        return await service.save_composition_state(
            session_id,
            CompositionStateData(is_valid=True),
            provenance="session_seed",
            session_operation_context=context,
        )
    finally:
        await service._run_sync(authority.release, context)


def _aws_settings(tmp_path: Path, **overrides: object) -> WebSettings:
    return _external_settings(tmp_path, "aws-ecs", **overrides)


def _external_settings(tmp_path: Path, deployment_target: str, **overrides: object) -> WebSettings:
    data_dir = tmp_path / "data"
    payload_dir = tmp_path / "payload"
    for directory in (data_dir, data_dir / "blobs", payload_dir):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
    if deployment_target == "aws-ecs":
        # aws-ecs uniquely requires authenticated TLS pinned to the immutable
        # RDS trust root (deployment_contract._has_approved_aws_ecs_tls_query).
        tls_query = f"sslmode=verify-full&sslrootcert={aws_rds_trust_module.AWS_RDS_GLOBAL_BUNDLE_PATH}"
    else:
        # Non-aws external targets still exercise authenticated TLS, but may
        # trust the platform's certificate store.
        tls_query = "sslmode=verify-full&sslrootcert=system"
    session_db_url = f"postgresql+psycopg://runtime:session-secret@db/session?{tls_query}"
    landscape_url = f"postgresql+psycopg://runtime:landscape-secret@db/landscape?{tls_query}"
    values: dict[str, object] = {
        "deployment_target": deployment_target,
        "deployment_state_mode": "external-postgresql",
        "host": "0.0.0.0" if deployment_target in {"docker-compose", "aws-ecs", "azure-container-apps", "kubernetes"} else "127.0.0.1",
        "payload_store_path": payload_dir,
        "session_db_url": session_db_url,
        "landscape_url": landscape_url,
        "secret_key": "this-app-external-startup-secret-is-long-enough",
        "shareable_link_signing_key": SecretBytes(bytes(range(32))),
    }
    if deployment_target == "aws-ecs":
        values.update(
            operator_telemetry="aws-otlp",
            operator_telemetry_environment="test",
            operator_telemetry_release="git-test",
            operator_telemetry_ecs_cluster="elspeth-test",
            operator_telemetry_ecs_service="elspeth-web",
            operator_telemetry_task_definition_family="elspeth-web-task",
            operator_telemetry_task_definition_revision="1",
        )
    values.update(overrides)
    return _settings(data_dir, **values)


class _StaticJsonResponse:
    """Minimal httpx-like response stub for lifespan discovery tests."""

    def __init__(self, payload: object) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self._payload


class _StaticAsyncClient:
    """Minimal async context manager stub for patched httpx.AsyncClient."""

    def __init__(self, responses: list[_StaticJsonResponse]) -> None:
        self._responses = iter(responses)

    async def __aenter__(self) -> _StaticAsyncClient:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def get(self, url: str) -> _StaticJsonResponse:
        del url
        return next(self._responses)

    async def request(self, method: str, url: str) -> _StaticJsonResponse:
        request = httpx.Request(method, url)
        raise httpx.ConnectError("catalog probe disabled in test", request=request)


class _EnteringAsyncClientRaises:
    """Async client stub whose context enter fails before a request exists."""

    async def __aenter__(self) -> _EnteringAsyncClientRaises:
        raise OSError("catalog client context failed")

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _RecordingCounter:
    """Counter fake for composer boot telemetry assertions."""

    def __init__(self) -> None:
        self.calls: list[tuple[int | float, dict[str, object]]] = []

    def add(self, amount: int | float, attributes: dict[str, object]) -> None:
        self.calls.append((amount, dict(attributes)))


class _RecordingHistogram:
    """Histogram fake for composer boot telemetry assertions."""

    def __init__(self) -> None:
        self.calls: list[tuple[int | float, dict[str, object]]] = []

    def record(self, value: int | float, attributes: dict[str, object]) -> None:
        self.calls.append((value, dict(attributes)))


class _RecordingExecutionService:
    """Execution-service fake for lifespan and orphan-cleanup tests."""

    def __init__(
        self,
        *,
        live_run_ids: frozenset[str] = frozenset(),
        get_live_run_ids_error: BaseException | None = None,
    ) -> None:
        self._live_run_ids = live_run_ids
        self._get_live_run_ids_error = get_live_run_ids_error
        self.get_live_run_ids_calls = 0
        self.catalog_snapshots: list[tuple[str, str]] = []
        self.shutdown_calls = 0
        self.executor_join_calls = 0
        self._shutdown_finalizer: ApplicationFinalizerCapability | None = None

    def set_shutdown_finalizer(self, capability: ApplicationFinalizerCapability) -> None:
        if not isinstance(capability, ApplicationFinalizerCapability):
            raise TypeError("Execution fake requires an owned finalizer")
        if capability.kind is not ApplicationFinalizerKind.EXECUTION_EXECUTOR_JOIN:
            raise TypeError("Execution fake requires its executor finalizer")
        if self._shutdown_finalizer is not None:
            raise RuntimeError("Execution fake finalizer already registered")
        self._shutdown_finalizer = capability

    def join_executor_shutdown(self) -> None:
        self.executor_join_calls += 1

    def get_live_run_ids(self) -> frozenset[str]:
        self.get_live_run_ids_calls += 1
        if self._get_live_run_ids_error is not None:
            raise self._get_live_run_ids_error
        return self._live_run_ids

    def set_openrouter_catalog_snapshot(self, *, sha256: str, source: str) -> None:
        self.catalog_snapshots.append((sha256, source))

    async def shutdown(self) -> None:
        self.shutdown_calls += 1
        if self._shutdown_finalizer is None:
            await run_sync_in_worker(self.join_executor_shutdown)
        else:
            await run_application_finalizer_in_worker(self._shutdown_finalizer)


class _RecordingOperatorTelemetry:
    def __init__(self) -> None:
        self.shutdown_calls = 0

    async def shutdown(self) -> None:
        self.shutdown_calls += 1


_CancelOrphanedRuns = Callable[..., Awaitable[int]]


class _RecordingSessionService:
    """Session-service fake for periodic orphan-cleanup tests."""

    def __init__(
        self,
        *,
        cancel_result: int = 0,
        cancel_side_effect: _CancelOrphanedRuns | None = None,
    ) -> None:
        self._cancel_result = cancel_result
        self._cancel_side_effect = cancel_side_effect
        self.cancel_all_orphaned_runs_calls: list[dict[str, object]] = []

    async def reconcile_consumed_archives(self) -> int:
        return 0

    async def cancel_all_orphaned_runs(self, **kwargs: object) -> int:
        self.cancel_all_orphaned_runs_calls.append(dict(kwargs))
        if self._cancel_side_effect is not None:
            return await self._cancel_side_effect(**kwargs)
        return self._cancel_result


class TestCreateApp:
    """Tests for create_app()."""

    def test_openapi_identifies_protected_operations(self, tmp_path: Path) -> None:
        schema = create_app(_settings(tmp_path)).openapi()
        public = {
            "/api/auth/login",
            "/api/auth/register",
            "/api/auth/verify-email",
            "/api/auth/config",
            "/api/auth/sso/start",
            "/api/auth/sso/callback",
            "/api/auth/sso/complete",
            "/api/health",
            "/api/ready",
            "/api/system/status",
        }
        assert schema["components"]["securitySchemes"]["UserBearer"]["scheme"] == "bearer"
        for path, operations in schema["paths"].items():
            for operation in operations.values():
                assert operation.get("security", []) == ([] if path in public else [{"UserBearer": []}]), path

    def test_openapi_describes_runtime_content_types(self, tmp_path: Path) -> None:
        paths = create_app(_settings(tmp_path)).openapi()["paths"]
        base = "/api/sessions/{session_id}"
        stream = paths[base + "/operations/{operation_id}/stream"]["get"]["responses"]["200"]
        assert set(stream["content"]) == {"text/event-stream"}
        for endpoint, expected_header in [("content", "X-Content-SHA256"), ("preview", "X-Preview-Truncated")]:
            response = paths[base + "/blobs/{blob_id}/" + endpoint]["get"]["responses"]["200"]
            assert response["content"]["application/pdf"]["schema"]["format"] == "binary"
            assert expected_header in response["headers"]
        download = paths["/api/runs/{run_id}/outputs/{artifact_id}/content"]["get"]
        assert any(p["name"] == "Range" and p["in"] == "header" for p in download["parameters"])
        for status in ["200", "206"]:
            assert set(download["responses"][status]["content"]) == {"application/octet-stream"}
        assert "Content-Range" in download["responses"]["206"]["headers"]

    def test_openapi_describes_execution_acknowledgements(self, tmp_path: Path) -> None:
        schema = create_app(_settings(tmp_path)).openapi()
        responses = schema["paths"]["/api/sessions/{session_id}/execute"]["post"]["responses"]
        models = schema["components"]["schemas"]
        accepted = responses["202"]["content"]["application/json"]["schema"]["$ref"].split("/")[-1]
        assert models[accepted]["required"] == ["run_id"]
        envelope = responses["428"]["content"]["application/json"]["schema"]["$ref"].split("/")[-1]
        alternatives = models[envelope]["properties"]["detail"]["anyOf"]
        guards = set()
        for variant in alternatives:
            fields = models[variant["$ref"].split("/")[-1]]["properties"]
            guard_name = next(name for name in fields if name.endswith("_guard"))
            guard = models[fields[guard_name]["$ref"].split("/")[-1]]
            assert "ack_token" in guard["required"]
            guards.add((fields["error_type"]["const"], guard_name))
        assert guards == {
            ("execution_fanout_ack_required", "fanout_guard"),
            ("execution_secret_approval_required", "secret_guard"),
        }

    def test_returns_fastapi_instance_with_correct_title(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        assert app.title == "ELSPETH Web"

    def test_returns_fastapi_instance_with_correct_version(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        assert app.version == __version__
        assert app.openapi()["info"]["version"] == __version__

    def test_default_settings_when_none_passed(self, tmp_path) -> None:
        # create_app(None) uses WebSettings() which defaults data_dir to "data".
        # That won't exist in tests, so we pass explicit settings instead.
        app = create_app(_settings(tmp_path))
        assert app.state.settings.port == 8451

    def test_settings_stored_on_app_state(self, tmp_path) -> None:
        settings = _settings(tmp_path, port=9999)
        app = create_app(settings)
        assert app.state.settings is settings
        assert app.state.settings.port == 9999

    def test_storage_quota_refusals_use_the_auth_audit_recorder(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        record = app.state.auth_audit_recorder.record_quota_exceeded
        assert app.state.blob_service._quota_exceeded_recorder == record
        assert app.state.blob_service._session_operation_authority._quota_exceeded_recorder == record
        assert app.state.session_service.session_operation_authority is app.state.blob_service._session_operation_authority

    def test_blob_acquire_archive_race_maps_to_nonleaking_not_found(self, tmp_path, monkeypatch) -> None:
        """Archive may win after ownership verification but before lease acquire."""
        from elspeth.web.auth.middleware import get_current_user
        from elspeth.web.auth.models import UserIdentity
        from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost

        app = create_app(_settings(tmp_path))
        with app.state.session_engine.begin() as conn:
            _ensure_test_user(conn, identity_id="test-user")

        async def _mock_user() -> UserIdentity:
            return UserIdentity(user_id="test-user", username="test-user")

        app.dependency_overrides[get_current_user] = _mock_user
        client = TestClient(app, raise_server_exceptions=False)
        created = client.post("/api/sessions", json={"title": "Acquire race"})
        assert created.status_code == 201
        session_id = created.json()["id"]

        authority = app.state.session_service.session_operation_authority

        def _archive_won(**_kwargs: object) -> None:
            raise SessionOperationFenceLost(FenceLossReason.OWNER_INACTIVE)

        monkeypatch.setattr(authority, "acquire", _archive_won)
        response = client.get(f"/api/sessions/{session_id}/blobs/{uuid4()}")

        assert response.status_code == 404
        assert response.json() == {"detail": "Session not found"}
        assert "owner" not in response.text.lower()

    def test_repeated_create_app_reuses_process_telemetry_provider(self, tmp_path) -> None:
        first = create_app(_settings(tmp_path / "first"))
        second = create_app(_settings(tmp_path / "second"))

        # Independent ordinary test applications deliberately have distinct
        # nominal replaceable installation domains; production foreign-owner
        # reuse is refused before allocation by the installation controls.
        assert first.state.operator_telemetry is not second.state.operator_telemetry
        assert first.state.operator_telemetry.cleanup_owner.installation is not second.state.operator_telemetry.cleanup_owner.installation

    def test_app_metrics_bind_to_hermetic_runtime_provider(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        assert operator_telemetry_module._runtime is app.state.operator_telemetry
        app_module._COMPOSER_BOOT_CONFIG_COUNTER.add(1, {"surface": "unit-test"})
        registry = app.state.operator_telemetry.cleanup_owner.installation.registry
        families = list(registry.collect())
        family = next(family for family in families if family.name == "composer_boot_config")
        sample = next(
            sample for sample in family.samples if sample.name == "composer_boot_config_total" and sample.labels["surface"] == "unit-test"
        )
        assert sample.value == 1

    def test_invalid_aws_operator_policy_fails_before_provider_bootstrap(self, tmp_path) -> None:
        settings = _aws_settings(tmp_path, operator_telemetry="prometheus")

        with (
            patch("elspeth.web.app.bootstrap_operator_telemetry") as bootstrap,
            pytest.raises(AwsEcsStartupContractError, match="operator_telemetry"),
        ):
            create_app(settings)

        bootstrap.assert_not_called()

    def test_loopback_default_secret_key_rejected_without_pytest_module(self, tmp_path, monkeypatch) -> None:
        """Loopback bind is not proof the service is unreachable behind a proxy."""
        settings = _settings(tmp_path, host="127.0.0.1")
        monkeypatch.delitem(sys.modules, "pytest", raising=False)
        monkeypatch.delenv("ELSPETH_ENV", raising=False)

        with pytest.raises(SystemExit, match="secret_key is set to the default value"):
            create_app(settings)

    def test_abandoned_app_disposes_session_engine(self, tmp_path, monkeypatch) -> None:
        """Unit tests often instantiate ``create_app`` without running lifespan."""
        app = create_app(_settings(tmp_path))
        disposed = False
        original_dispose = app.state.session_engine.dispose

        def dispose() -> None:
            nonlocal disposed
            disposed = True
            original_dispose()

        monkeypatch.setattr(app.state.session_engine, "dispose", dispose)
        app_ref = weakref.ref(app)

        del app
        gc.collect()

        assert app_ref() is None
        assert disposed

    def test_readiness_runner_and_cache_are_process_state_and_runner_is_finalized(self, tmp_path, monkeypatch) -> None:
        app = create_app(_settings(tmp_path))
        assert isinstance(app.state.readiness_probe_runner, ReadinessProbeRunner)
        assert isinstance(app.state.readiness_cache, ReadinessCache)
        closed = False
        original_close = app.state.readiness_probe_runner.close

        def close() -> None:
            nonlocal closed
            closed = True
            original_close()

        monkeypatch.setattr(app.state.readiness_probe_runner, "close", close)
        app_ref = weakref.ref(app)
        del app
        gc.collect()
        assert app_ref() is None
        assert closed is True


def _record_readiness_path(timeline: Timeline, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mark the readiness request's steps: the route reaching the cache, the report, each probe's call and its worker.

    Each mark is when the step was seen; a step that raises is marked as raising, not as returning.
    """
    cache: ReadinessCache = app.state.readiness_cache
    real_admit = cache.get_or_compute
    real_report = readiness_report  # the object app.py imported; the wrapper is patched over app.py's name
    real_run = ReadinessProbeRunner.run

    async def timed_admit(compute: Callable[[], Awaitable[ReadinessReport]]) -> ReadinessReport:
        timeline.mark("readiness route reached the cache")
        try:
            report = await real_admit(compute)
        except BaseException as error:
            timeline.mark(f"readiness cache raised {type(error).__name__}")
            raise
        timeline.mark("readiness cache returned a report")
        return report

    async def timed_report(*args: Any, **kwargs: Any) -> ReadinessReport:
        timeline.mark("readiness_report entered")
        try:
            report = await real_report(*args, **kwargs)
        except BaseException as error:
            timeline.mark(f"readiness_report raised {type(error).__name__}")
            raise
        timeline.mark("readiness_report returned")
        return report

    async def timed_run(
        runner: ReadinessProbeRunner, label: Any, check_names: tuple[str, ...], fn: Callable[..., Any], *args: object
    ) -> Any:
        timeline.mark(f"probe {label}: runner called (before its lock and executor submission)")

        def timed_fn(*fn_args: object) -> Any:
            timeline.mark(f"probe {label}: worker started")
            try:
                result = fn(*fn_args)
            except BaseException as error:
                timeline.mark(f"probe {label}: worker raised {type(error).__name__}")
                raise
            timeline.mark(f"probe {label}: worker finished")
            return result

        return await real_run(runner, label, check_names, timed_fn, *args)

    monkeypatch.setattr(cache, "get_or_compute", timed_admit)
    monkeypatch.setattr(app_module, "readiness_report", timed_report)
    monkeypatch.setattr(ReadinessProbeRunner, "run", timed_run)


class TestHealthEndpoint:
    """Tests for GET /api/health."""

    def test_health_returns_200(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        response = client.get("/api/health")
        assert response.status_code == 200

    def test_health_returns_ok_status(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        response = client.get("/api/health")
        assert response.json() == {"status": "ok"}

    @pytest.mark.asyncio
    @pytest.mark.timing_sensitive
    async def test_health_responds_during_malicious_jinja_render(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        attempted = threading.Event()

        def render_nested_loops() -> None:
            attempted.set()
            PromptTemplate("{% for a in range(100000) %}{% for b in range(100000) %}{% set x = a + b %}{% endfor %}{% endfor %}").render({})

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # State validation and review debt on the YAML route use this same
            # bounded pool; the synchronous child-process wait runs off-loop.
            task = asyncio.create_task(run_sync_in_worker(render_nested_loops))
            await asyncio.sleep(0.3)
            assert await asyncio.to_thread(attempted.wait, _WORKER_ENTRY_SECONDS)
            assert not task.done()
            started = asyncio.get_running_loop().time()
            health = await client.get("/api/health")
            assert asyncio.get_running_loop().time() - started < 0.5
            assert health.status_code == 200
            assert health.json() == {"status": "ok"}
            with pytest.raises(TemplateError):
                await task

    def test_health_stays_shallow_when_readiness_is_not_ready(self, tmp_path, monkeypatch) -> None:
        app = create_app(_settings(tmp_path))

        async def failed(*_args: object, **_kwargs: object) -> ReadinessReport:
            return ReadinessReport(False, tuple(ReadinessCheck(name, False, "static failure") for name in READINESS_CHECK_NAMES))

        monkeypatch.setattr(app_module, "readiness_report", failed)
        client = TestClient(app)
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/api/ready").status_code == 503

    @pytest.mark.asyncio
    @pytest.mark.timing_sensitive
    async def test_health_remains_responsive_while_blob_resolution_blocks_in_worker(self, tmp_path, monkeypatch) -> None:
        import elspeth.web.readiness as readiness_module

        timeline = Timeline()
        app = create_app(_settings(tmp_path))
        entered = threading.Event()
        release = threading.Event()
        real_resolver = readiness_module.managed_blob_directory

        def blocked_resolver(data_dir: str):
            timeline.mark("blob resolver entered")
            entered.set()
            release.wait()
            return real_resolver(data_dir)

        monkeypatch.setattr("elspeth.web.readiness.managed_blob_directory", blocked_resolver)
        _record_readiness_path(timeline, app, monkeypatch)

        def wait_for_resolver() -> bool:
            timeline.mark("wait for the blob resolver started")
            reached = entered.wait(_WORKER_ENTRY_SECONDS)
            timeline.mark(f"wait for the blob resolver ended: entered={reached}")
            return reached

        transport = httpx.ASGITransport(app=app)
        async with timeline.capture(), httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            ready_task = asyncio.create_task(client.get("/api/ready"))
            timeline.mark("/api/ready request task created")
            timeline.follow(ready_task, "/api/ready")
            try:
                assert await asyncio.to_thread(wait_for_resolver)
                started = asyncio.get_running_loop().time()
                health = await client.get("/api/health")
                assert asyncio.get_running_loop().time() - started < 0.5
                assert health.status_code == 200
                assert health.json() == {"status": "ok"}
            finally:
                release.set()
            await ready_task


class TestReadinessEndpoint:
    def test_open_local_governance_returns_named_http_503(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Real probes run; a timeout would replace the auth detail asserted below.
        raise_readiness_deadlines(monkeypatch)
        app = create_app(_settings(tmp_path, workflow_governance="on", compartment_id="compartment-a"))

        response = TestClient(app).get("/api/ready")

        assert response.status_code == 503
        payload = response.json()
        assert payload["ready"] is False
        auth_mode = next(check for check in payload["checks"] if check["name"] == "auth_mode")
        assert auth_mode["ok"] is False
        assert "workflow_governance=on" in auth_mode["detail"]
        assert "auth_provider=local" in auth_mode["detail"]
        assert "registration_mode=open" in auth_mode["detail"]

    def test_ready_returns_200_with_exact_nine_check_json(self, tmp_path, monkeypatch) -> None:
        app = create_app(_settings(tmp_path))
        checks = tuple(ReadinessCheck(name, True, "ok") for name in READINESS_CHECK_NAMES)

        async def green(*_args: object, **_kwargs: object) -> ReadinessReport:
            return ReadinessReport(True, checks)

        monkeypatch.setattr(app_module, "readiness_report", green)
        response = TestClient(app).get("/api/ready")
        assert response.status_code == 200
        assert response.json() == {
            "ready": True,
            "checks": [{"name": name, "ok": True, "detail": "ok"} for name in READINESS_CHECK_NAMES],
        }

    def test_ready_returns_redacted_503_for_dependency_failure(self, tmp_path, monkeypatch) -> None:
        app = create_app(_settings(tmp_path))
        checks = tuple(
            ReadinessCheck(name, name != "session_db", "probe failed (OperationalError)" if name == "session_db" else "ok")
            for name in READINESS_CHECK_NAMES
        )

        async def failed(*_args: object, **_kwargs: object) -> ReadinessReport:
            return ReadinessReport(False, checks)

        monkeypatch.setattr(app_module, "readiness_report", failed)
        response = TestClient(app).get("/api/ready")
        assert response.status_code == 503
        rendered = response.text
        assert "OperationalError" in rendered
        assert "RAW_URL_SENTINEL" not in rendered
        assert "/private/path" not in rendered

    def test_route_timeout_covers_cache_wait_and_returns_exact_static_report(self, tmp_path, monkeypatch) -> None:
        app = create_app(_settings(tmp_path))
        seen: list[float] = []

        class ImmediateTimeout:
            async def __aenter__(self) -> None:
                raise TimeoutError

            async def __aexit__(self, *_args: object) -> None:
                return None

        def timeout(seconds: float) -> ImmediateTimeout:
            seen.append(seconds)
            return ImmediateTimeout()

        monkeypatch.setattr(app_module.asyncio, "timeout", timeout)
        response = TestClient(app).get("/api/ready")
        assert seen == [app_module._READINESS_ROUTE_COMPUTE_TIMEOUT_SECONDS]
        assert response.status_code == 503
        payload = response.json()
        assert [check["name"] for check in payload["checks"]] == list(READINESS_CHECK_NAMES)
        assert all(check["detail"] == "readiness request timed out" for check in payload["checks"])

    @pytest.mark.asyncio
    @pytest.mark.timing_sensitive
    async def test_never_finishing_compute_returns_fallback_within_hard_five_second_ceiling(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        app = create_app(_settings(tmp_path))
        started = asyncio.Event()

        async def never_finishes(*_args: object, **_kwargs: object) -> ReadinessReport:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        monkeypatch.setattr(app_module, "readiness_report", never_finishes)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            before = time.monotonic()
            response = await client.get("/api/ready")
            elapsed = time.monotonic() - before

        assert started.is_set()
        assert response.status_code == 503
        assert elapsed < 5.0
        assert [check["name"] for check in response.json()["checks"]] == list(READINESS_CHECK_NAMES)
        shared_task = app.state.readiness_cache._task
        assert shared_task is not None
        shared_task.cancel()
        await asyncio.gather(shared_task, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_cancelled_leading_request_keeps_one_shared_batch_for_follower(self, tmp_path, monkeypatch) -> None:
        # The follower's own route deadline is not under test here.
        raise_readiness_deadlines(monkeypatch)
        app = create_app(_settings(tmp_path))
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0
        checks = tuple(ReadinessCheck(name, True, "ok") for name in READINESS_CHECK_NAMES)

        async def slow(*_args: object, **_kwargs: object) -> ReadinessReport:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return ReadinessReport(True, checks)

        monkeypatch.setattr(app_module, "readiness_report", slow)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            leader = asyncio.create_task(client.get("/api/ready"))
            await started.wait()
            follower = asyncio.create_task(client.get("/api/ready"))
            await asyncio.sleep(0)
            leader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await leader
            assert calls == 1
            release.set()
            response = await follower
        assert response.status_code == 200
        assert calls == 1


class TestSystemStatusEndpoint:
    """Tests for GET /api/system/status."""

    def test_reports_configured_composer_timeout(self, tmp_path) -> None:
        """The SPA derives its compose abort ceiling from this field.

        The client-side compose cap must sit ABOVE the backend wall clock
        (composer_timeout_seconds) so the backend's structured 422 always
        beats the client abort. The wall clock is deployment-configurable
        with no fixed maximum (only transport-ceiling headroom), so a
        hard-coded frontend constant cannot satisfy the invariant — the
        SPA reads the configured value here at boot and adds its own
        grace margin.
        """
        app = create_app(
            _settings(
                tmp_path,
                composer_timeout_seconds=300.0,
                composer_transport_idle_ceiling_seconds=400.0,
            )
        )
        client = TestClient(app)
        response = client.get("/api/system/status")
        assert response.status_code == 200
        assert response.json()["composer_timeout_seconds"] == 300.0

    @pytest.mark.parametrize("enabled", [True, False])
    def test_reports_server_only_secret_mode_and_enforces_it(self, tmp_path, enabled: bool) -> None:
        """The SPA hides the add-a-key form from this flag; the API enforces it."""
        from elspeth.web.auth.middleware import get_current_user
        from elspeth.web.auth.models import UserIdentity

        app = create_app(_settings(tmp_path, user_secrets_enabled=enabled))
        client = TestClient(app)

        assert client.get("/api/system/status").json()["user_secrets_enabled"] is enabled
        assert app.state.secret_service.user_secrets_enabled is enabled

        if not enabled:
            with app.state.session_engine.begin() as conn:
                _ensure_test_user(conn, identity_id="alice")

            # Through the REAL app: its StarletteHTTPException handler rewrites
            # structured error bodies, so the typed discriminator must survive it.
            async def _mock_user() -> UserIdentity:
                return UserIdentity(user_id="alice", username="alice")

            app.dependency_overrides[get_current_user] = _mock_user
            refused = client.post("/api/secrets", json={"name": "MY_KEY", "value": "super-secret-value"})
            assert refused.status_code == 403
            assert refused.json()["detail"]["error_type"] == "user_secrets_disabled"
            assert "super-secret-value" not in refused.text

    def test_classification_banner_defaults_to_null(self, tmp_path) -> None:
        """An undeclared deployment renders no protective-marking banner."""
        app = create_app(_settings(tmp_path))
        response = TestClient(app).get("/api/system/status")
        assert response.status_code == 200
        assert response.json()["classification_banner"] is None

    @pytest.mark.parametrize(
        "marking",
        ["unofficial", "official", "official_sensitive", "protected", "protected_cabinet"],
    )
    def test_reports_the_declared_classification_banner(self, tmp_path, marking: str) -> None:
        """Every marking in the closed vocabulary reaches the SPA verbatim."""
        app = create_app(_settings(tmp_path, classification_banner=marking))
        response = TestClient(app).get("/api/system/status")
        assert response.status_code == 200
        assert response.json()["classification_banner"] == marking

    def test_classification_banner_vocabulary_is_closed(self, tmp_path) -> None:
        """Markings above PROTECTED (and typos) are not declarable.

        An unsupported marking (e.g. "secret") must fail settings load rather
        than silently render an unstyled banner claiming a protection level
        the deployment does not implement.
        """
        with pytest.raises(ValidationError):
            _settings(tmp_path, classification_banner="secret")

    def test_reports_the_deployed_frontend_build_identity(self, tmp_path) -> None:
        """Deploy-cache coherence beacon: stale tabs must self-announce.

        After a rebuild, an open tab kept running the previous bundle against
        the new dist — lazy chunks 404'd (vite emptyOutDir wipes old hashed
        assets) and newly-shipped features were silently absent. The status
        payload the SPA already polls carries the served bundle's identity so
        the client can compare it with its own and offer a refresh.
        """
        from elspeth.web.app import _frontend_build_identity

        app = create_app(_settings(tmp_path))
        response = TestClient(app).get("/api/system/status")

        assert response.status_code == 200
        body = response.json()
        assert "frontend_build" in body
        # The unit app serves the repo's real dist when present; the value is
        # either the parsed entry asset name or null (dist absent in CI).
        expected = _frontend_build_identity(Path(app_module.__file__).parent / "frontend" / "dist")
        assert body["frontend_build"] == expected

    def test_frontend_build_identity_parses_the_entry_asset(self, tmp_path) -> None:
        from elspeth.web.app import _frontend_build_identity

        dist = tmp_path / "dist"
        dist.mkdir()
        (dist / "index.html").write_text(
            '<html><head><script type="module" crossorigin src="/assets/index-Bk0OsIay.js"></script>'
            '<link rel="stylesheet" href="/assets/index-abc123.css"></head><body></body></html>'
        )
        assert _frontend_build_identity(dist) == "index-Bk0OsIay.js"
        # Absent dist (dev/test deployments): the beacon disarms with null.
        assert _frontend_build_identity(tmp_path / "missing") is None
        # An index.html without a hashed entry asset also disarms.
        (dist / "index.html").write_text("<html><body>plain</body></html>")
        assert _frontend_build_identity(dist) is None

    def test_reports_separate_plugin_policy_rows_and_missing_tutorial_profile(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        response = TestClient(app).get("/api/system/status")

        assert response.status_code == 200
        body = response.json()
        assert body["tutorial_ready"] is False
        assert [row["id"] for row in body["plugin_policy_readiness"]["rows"]] == [
            "policy_compilation",
            "required_core",
            "local_capability_configuration",
            "live_health",
            "tutorial_profile",
            "tutorial_required_control_coverage",
        ]

    def test_configured_keyless_tutorial_profile_is_boot_ready(self, tmp_path) -> None:
        app = create_app(
            _settings(
                tmp_path,
                llm_profiles={
                    "tutorial-default": {
                        "provider": "bedrock",
                        "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
                        "region_name": "ap-southeast-2",
                    }
                },
                default_llm_profile="tutorial-default",
            )
        )
        response = TestClient(app).get("/api/system/status")

        assert response.status_code == 200
        assert response.json()["tutorial_ready"] is True

    def test_required_sole_control_is_boot_ready_without_preference(self, tmp_path) -> None:
        app = create_app(
            _settings(
                tmp_path,
                plugin_allowlist=("transform:azure_prompt_shield",),
                plugin_control_modes={"prompt_shield": "required"},
            )
        )

        response = TestClient(app).get("/api/system/status")

        assert response.status_code == 200
        rows = {row["id"]: row for row in response.json()["plugin_policy_readiness"]["rows"]}
        assert rows["local_capability_configuration"]["status"] == "ok"
        assert rows["local_capability_configuration"]["detail"] is None

    def test_reports_the_default_advisor_model_when_unset(self, tmp_path) -> None:
        """An operator who sets nothing sees the code default, not null.

        ``WebSettings.composer_advisor_model`` is a non-null ``str`` with a code
        default and WebSettings has no advisor-disabled setting, so there is no
        disabled state for the payload to report as null: the field is the
        model that gates completion for THIS deployment, whatever supplied it.
        """
        app = create_app(_settings(tmp_path))
        response = TestClient(app).get("/api/system/status")

        assert response.status_code == 200
        body = response.json()
        assert body["composer_advisor_model"] == WebSettings.model_fields["composer_advisor_model"].default
        assert body["composer_model"] == "gpt-5.5"

    def test_reports_the_configured_advisor_model(self, tmp_path) -> None:
        """A served override reaches the payload verbatim, beside the planner.

        Live, the served env overrides the code default; without this field
        the only way to learn which model gated completion was to read it
        back out of ``llm_call_audit`` rows.
        """
        app = create_app(_settings(tmp_path, composer_advisor_model="anthropic/claude-opus-4-7"))
        response = TestClient(app).get("/api/system/status")

        assert response.status_code == 200
        body = response.json()
        assert body["composer_advisor_model"] == "anthropic/claude-opus-4-7"
        assert body["composer_model"] == "gpt-5.5"


class TestMetricsEndpoint:
    """Tests for GET /metrics (Prometheus scrape endpoint)."""

    @staticmethod
    def _authed_client(tmp_path) -> TestClient:
        from elspeth.web.auth.middleware import get_current_user
        from elspeth.web.auth.models import UserIdentity

        app = create_app(_settings(tmp_path))

        async def _mock_user() -> UserIdentity:
            return UserIdentity(user_id="metrics-user", username="metrics-user")

        app.dependency_overrides[get_current_user] = _mock_user
        return TestClient(app)

    def test_metrics_requires_auth(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        response = client.get("/metrics")
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == 'Bearer realm="metrics"'
        assert response.headers["cache-control"] == "no-store"

    def test_authenticated_tenant_cannot_scrape_process_global_metrics(self, tmp_path) -> None:
        client = self._authed_client(tmp_path)

        response = client.get("/metrics", headers={"Authorization": "Bearer tenant-user-b"})

        assert response.status_code == 401
        assert response.headers["www-authenticate"] == 'Bearer realm="metrics"'
        assert response.headers["cache-control"] == "no-store"

    def test_metrics_scrape_fails_closed_on_tenant_identifier_labels(self, tmp_path) -> None:
        client = self._authed_client(tmp_path)
        unsafe_exposition = (
            b"# TYPE execution_progress_broadcast_dropped_total counter\n"
            b'execution_progress_broadcast_dropped_total{reason="queue_full",run_id="run-user-a"} 1\n'
        )

        with patch("elspeth.web.app.generate_latest", return_value=unsafe_exposition):
            response = client.get("/metrics", headers={"Authorization": "Bearer operator-metrics-token-for-tests-0001"})

        assert response.status_code == 503
        assert response.content == b"# scrape failed\n"
        assert b"run-user-a" not in response.content
        assert response.headers["cache-control"] == "no-store"

    def test_metrics_returns_plaintext_on_success(self, tmp_path) -> None:
        client = self._authed_client(tmp_path)
        response = client.get("/metrics", headers={"Authorization": "Bearer operator-metrics-token-for-tests-0001"})
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert response.headers["cache-control"] == "no-store"
        assert 'run_id="' not in response.text
        assert 'session_id="' not in response.text
        assert 'user_id="' not in response.text

    def test_metrics_is_disabled_when_operator_token_is_unset(self, tmp_path) -> None:
        client = TestClient(create_app(_settings(tmp_path, operator_metrics_bearer_token=None)))

        response = client.get("/metrics", headers={"Authorization": "Bearer tenant-user"})

        assert response.status_code == 404
        assert response.headers["cache-control"] == "no-store"

    def test_metrics_scrape_failure_returns_503_and_records_cause(self, tmp_path) -> None:
        """A third-party collector raising inside generate_latest() must not
        leak a traceback into the response and must not drop the error
        silently. The handler returns a fixed 503 and records *why* via slog
        (sanctioned telemetry-system-failure logging per the
        ``logging-telemetry-policy`` skill §Logging Policy), carrying
        a bounded detail that identifies which collector broke.
        """
        client = self._authed_client(tmp_path)
        boom = RuntimeError("collector 'broken_metric' raised during collect()")
        with (
            patch("elspeth.web.app.generate_latest", side_effect=boom),
            capture_logs() as logs,
        ):
            response = client.get("/metrics", headers={"Authorization": "Bearer operator-metrics-token-for-tests-0001"})
        assert response.status_code == 503
        assert response.content == b"# scrape failed\n"
        events = [e for e in logs if e.get("event") == "prometheus_scrape_failed"]
        assert len(events) == 1, f"expected one scrape-failure log, got {logs!r}"
        assert events[0]["exc_class"] == "RuntimeError"
        assert "broken_metric" in events[0]["detail"]


class TestCORSMiddleware:
    """Tests that CORS middleware is configured."""

    def test_allowed_desktop_origin_can_read_client_response_headers(self, tmp_path: Path) -> None:
        origin = "https://desktop.example.test"
        client = TestClient(create_app(_settings(tmp_path, cors_origins=[origin])))
        response = client.get("/api/health", headers={"Origin": origin})

        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == origin
        assert response.headers["x-request-id"]
        assert response.headers["x-elspeth-instance"]
        exposed = {name.strip().lower() for name in response.headers.get("access-control-expose-headers", "").split(",")}
        assert exposed == {
            "accept-ranges",
            "content-disposition",
            "content-range",
            "retry-after",
            "www-authenticate",
            "x-content-sha256",
            "x-elspeth-end-review-rows-omitted",
            "x-elspeth-instance",
            "x-elspeth-plugin-snapshot",
            "x-preview-limit",
            "x-preview-truncated",
            "x-request-id",
        }

        local_response = client.get("/api/health")
        assert local_response.status_code == 200
        assert local_response.json() == response.json()
        assert local_response.headers["x-request-id"]
        assert "access-control-expose-headers" not in local_response.headers

    def test_cors_allows_configured_origin(self, tmp_path) -> None:
        settings = _settings(tmp_path, cors_origins=["http://localhost:5173"])
        app = create_app(settings)
        client = TestClient(app)
        response = client.options(
            "/api/health",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.headers.get("access-control-allow-origin") == "http://localhost:5173"

    def test_cors_rejects_unconfigured_origin(self, tmp_path) -> None:
        settings = _settings(tmp_path, cors_origins=["http://localhost:5173"])
        app = create_app(settings)
        client = TestClient(app)
        response = client.options(
            "/api/health",
            headers={
                "Origin": "http://evil.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        # Starlette CORS middleware omits the header for disallowed origins
        assert "access-control-allow-origin" not in response.headers


class TestBrowserDocumentHeaders:
    """The SPA response carries callback secrecy and exact runtime CSP."""

    @staticmethod
    def _csp_directives(response: httpx.Response) -> dict[str, tuple[str, ...]]:
        directives: dict[str, tuple[str, ...]] = {}
        for raw_directive in response.headers["Content-Security-Policy"].split(";"):
            parts = raw_directive.split()
            if not parts:
                continue
            name, *sources = parts
            assert name not in directives, f"duplicate CSP directive: {name}"
            directives[name] = tuple(sources)
        return directives

    @staticmethod
    def _app() -> FastAPI:
        app = FastAPI()
        app.add_middleware(_BrowserDocumentHeadersMiddleware)

        @app.get("/")
        def index() -> StarletteResponse:
            return StarletteResponse("<html></html>", media_type="text/html")

        return app

    def test_callback_document_is_no_referrer_and_non_cacheable(self) -> None:
        """The document policy is a constant: no request can widen it.

        The middleware once read ``app.state.oidc_token_endpoint`` and added
        that origin to ``connect-src`` for the browser-client code exchange.
        The exchange is the backend's now (spec D2), so the header carries no
        IdP origin at all and there is nothing left for a request to vary.
        """
        with TestClient(self._app()) as client:
            response = client.get("/?code=secret&state=state")
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert self._csp_directives(response) == {
            "default-src": ("'self'",),
            "script-src": ("'self'",),
            "style-src": ("'self'", "'unsafe-inline'"),
            "font-src": ("'self'",),
            "img-src": ("'self'", "data:"),
            "connect-src": ("'self'", "ws://localhost:*", "wss://localhost:*"),
            "frame-ancestors": ("'none'",),
        }
        # No third-party origin and no wildcard beyond the two local
        # WebSocket sources -- the guards the deleted origin-widening test
        # carried, kept as properties of the constant itself.
        policy = response.headers["Content-Security-Policy"]
        assert "https:" not in policy
        assert "*" not in policy.replace("ws://localhost:*", "").replace("wss://localhost:*", "")

    def test_static_spa_callback_and_hash_document_is_protected_without_mislabeling_api(self, tmp_path: Path) -> None:
        from starlette.staticfiles import StaticFiles

        dist = tmp_path / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("<html><body>SPA</body></html>", encoding="utf-8")

        app = FastAPI()
        app.add_middleware(_BrowserDocumentHeadersMiddleware)

        @app.get("/api/status")
        def status() -> dict[str, bool]:
            return {"ok": True}

        app.mount("/", StaticFiles(directory=dist, html=True), name="spa")

        with TestClient(app) as client:
            document = client.get("/?code=secret&state=state#/session-id")
            api = client.get("/api/status")

        assert document.status_code == 200
        assert document.text == "<html><body>SPA</body></html>"
        assert self._csp_directives(document)["frame-ancestors"] == ("'none'",)
        assert document.headers["X-Frame-Options"] == "DENY"
        assert "Content-Security-Policy" not in api.headers
        assert "X-Frame-Options" not in api.headers

    def test_source_index_has_no_static_csp_meta(self) -> None:
        index = (Path(__file__).parents[3] / "src/elspeth/web/frontend/index.html").read_text(encoding="utf-8")
        assert 'http-equiv="Content-Security-Policy"' not in index


class TestBodySizeLimitMiddleware:
    """Header rejection and ordinary request controls for the body ceiling."""

    @pytest.mark.asyncio
    async def test_rejects_oversized_content_length(self) -> None:
        # 11 MB declared > 10 MB cap. Body content itself doesn't matter
        # because the middleware checks the header and short-circuits before
        # reading the body.
        response = await self._dispatch_with_content_length(11_000_000)

        assert response.status_code == 413

    @pytest.mark.asyncio
    async def test_allows_under_limit_content_length(self) -> None:
        # Sanity check that the middleware does not over-reject — a
        # tiny declared body must still reach call_next, not be 413'd by the
        # size guard.
        response = await self._dispatch_with_content_length(2)
        assert response.status_code == 204

    @pytest.mark.asyncio
    async def test_allows_exact_content_length_boundary(self) -> None:
        response = await self._dispatch_with_content_length(_BodySizeLimitMiddleware._MAX_BODY_BYTES)
        assert response.status_code == 204

    @pytest.mark.asyncio
    async def test_rejects_one_byte_over_content_length_boundary(self) -> None:
        response = await self._dispatch_with_content_length(_BodySizeLimitMiddleware._MAX_BODY_BYTES + 1)
        assert response.status_code == 413

    @pytest.mark.asyncio
    @pytest.mark.parametrize("content_length", ["not-a-number", "-1", "+1", "1_000"])
    async def test_rejects_malformed_content_length_without_body_read(self, content_length: str) -> None:
        response = await self._dispatch_with_content_length(content_length)

        assert response.status_code == 400
        assert response.body == b'{"error": "Invalid Content-Length"}'

    @pytest.mark.asyncio
    async def test_missing_content_length_allows_bounded_body(self) -> None:
        response = await self._dispatch_with_content_length(None)
        assert response.status_code == 204

    async def _dispatch_with_content_length(self, content_length: int | str | None) -> StarletteResponse:
        messages: list[dict] = []

        async def downstream(scope, receive, send) -> None:
            await StarletteResponse(status_code=204)(scope, receive, send)

        scope = {"type": "http", "method": "POST", "path": "/api/health", "headers": []}
        if content_length is not None:
            scope["headers"] = [(b"content-length", str(content_length).encode("ascii"))]

        async def receive():
            if content_length is not None and (
                not str(content_length).isascii()
                or not str(content_length).isdecimal()
                or int(content_length) > _BodySizeLimitMiddleware._MAX_BODY_BYTES
            ):
                raise AssertionError("Rejected Content-Length must not read request bodies")
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        await _BodySizeLimitMiddleware(downstream)(scope, receive, send)
        assert messages[0]["type"] == "http.response.start"
        assert messages[1]["type"] == "http.response.body"
        return StarletteResponse(content=messages[1]["body"], status_code=messages[0]["status"])


class TestGetSettingsDependency:
    """Tests for get_settings() dependency provider."""

    def test_get_settings_returns_app_settings(self, tmp_path) -> None:
        settings = _settings(tmp_path, port=4242)
        app = create_app(settings)

        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/_test_settings",
                "headers": [],
                "app": app,
            }
        )

        assert get_settings(request).port == 4242


class TestCatalogWiring:
    """Tests that create_app() wires the catalog service into app state."""

    def test_catalog_service_on_app_state(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        assert app.state.catalog_service is not None

    def test_catalog_sources_endpoint_reachable(self, tmp_path) -> None:
        from elspeth.web.auth.middleware import get_current_user
        from elspeth.web.auth.models import UserIdentity

        app = create_app(_settings(tmp_path))

        async def _mock_user() -> UserIdentity:
            return UserIdentity(user_id="test-user", username="test-user")

        app.dependency_overrides[get_current_user] = _mock_user
        client = TestClient(app)
        response = client.get("/api/catalog/sources")
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)
        assert len(data) > 0


class TestCatalogAuthGating:
    """Catalog endpoints must require authentication.

    Commit 46b94fda widened the catalog's disclosure surface from the
    truncated base-class schema to the full Pydantic discriminated union
    (per-provider required fields, full docstrings). The v1 design decision
    to leave /api/catalog/* public (Sub-Spec 3, 2026-03-28) was made under
    the old, thinner payload; these tests pin the revised contract.
    """

    def test_catalog_sources_requires_auth(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        response = client.get("/api/catalog/sources")
        assert response.status_code == 401

    def test_catalog_transforms_requires_auth(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        response = client.get("/api/catalog/transforms")
        assert response.status_code == 401

    def test_catalog_sinks_requires_auth(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        response = client.get("/api/catalog/sinks")
        assert response.status_code == 401

    def test_catalog_schema_requires_auth(self, tmp_path) -> None:
        """The schema endpoint is the primary disclosure concern — reject
        anonymous access explicitly so a regression on the router gate
        doesn't reopen the full discriminated-union payload."""
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        response = client.get("/api/catalog/transforms/passthrough/schema")
        assert response.status_code == 401

    def test_catalog_accessible_with_auth(self, tmp_path) -> None:
        """Sanity: the gate doesn't break the authenticated path."""
        from elspeth.web.auth.middleware import get_current_user
        from elspeth.web.auth.models import UserIdentity

        app = create_app(_settings(tmp_path))

        async def _mock_user() -> UserIdentity:
            return UserIdentity(user_id="test-user", username="test-user")

        app.dependency_overrides[get_current_user] = _mock_user
        client = TestClient(app)
        response = client.get("/api/catalog/sources")
        assert response.status_code == 200


class TestAuthWiring:
    """Tests that create_app() wires auth provider into app state."""

    def test_auth_provider_on_app_state(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        assert app.state.auth_provider is not None

    def test_auth_audit_recorder_on_app_state(self, tmp_path) -> None:
        settings = _settings(tmp_path)
        app = create_app(settings)

        assert isinstance(app.state.auth_audit_recorder, AuthAuditRecorder)
        assert app.state.auth_audit_recorder.landscape_url == settings.get_landscape_url()

    def test_auth_routes_registered(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        # /api/auth/config is a public endpoint
        response = client.get("/api/auth/config")
        assert response.status_code == 200


class TestSessionWiring:
    """Tests that create_app() wires session service into app state."""

    def test_session_service_on_app_state(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        service = app.state.session_service
        assert service._operator_profile_registry is app.state.operator_profile_registry
        assert service._plugin_snapshot_factory.__self__ is app.state.plugin_snapshot_factory
        assert service._audit_access_log_authority is app.state.audit_access_log_authority
        assert service._skill_markdown_history_authority is app.state.skill_markdown_history_authority
        assert app.state.user_secret_store._mutation_authority is app.state.user_secret_authority

    def test_session_routes_registered(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        client = TestClient(app)
        # Without auth, should get 401
        response = client.get("/api/sessions")
        assert response.status_code == 401


class TestMultiWorkerEnforcement:
    """W10 -> R6: Hard-enforce single worker for WebSocket support.

    The ``_SESSION_BLOB_LOCKS`` registry in composer/tools.py is a
    process-local mutex map whose correctness depends on this guard
    rejecting every multi-worker signal (see composer/tools.py's
    PROCESS-LOCAL CORRECTNESS PRECONDITION block).  If the guard is
    relaxed on any code path without also replacing the lock registry
    with a cross-process primitive, two workers can interleave
    blob-file writes and DB rollbacks against the same session.  These
    tests regression-protect each detection code path the comment names.
    """

    @patch.dict("os.environ", {"WEB_CONCURRENCY": "4"})
    def test_raises_on_multi_worker(self, tmp_path) -> None:
        """Application factory rejects WEB_CONCURRENCY > 1."""
        with pytest.raises(RuntimeError, match=r"WEB_CONCURRENCY=4\) but is not supported"):
            create_app(_settings(tmp_path))

    @patch.dict("os.environ", {"WEB_CONCURRENCY": "1"})
    def test_single_worker_accepted(self, tmp_path) -> None:
        """No error when running with a single worker."""
        app = create_app(_settings(tmp_path))
        assert app is not None

    @patch.dict("os.environ", {"WEB_CONCURRENCY": "banana"})
    def test_invalid_web_concurrency_fails_closed(self, tmp_path) -> None:
        """A non-integer worker count is a deployment bug, not a silent default."""
        with pytest.raises(RuntimeError, match=r"WEB_CONCURRENCY='banana' is not a valid integer"):
            create_app(_settings(tmp_path))

    @patch.dict("os.environ", {"WEB_CONCURRENCY": "1"})
    def test_raises_on_uvicorn_workers_space_form(self, tmp_path, monkeypatch) -> None:
        """Reject ``uvicorn --workers 2`` (space-separated argv form)."""
        monkeypatch.setattr("sys.argv", ["uvicorn", "elspeth.web.app:create_app", "--workers", "2"])
        with pytest.raises(RuntimeError, match=r"--workers 2\) but is not supported"):
            create_app(_settings(tmp_path))

    @patch.dict("os.environ", {"WEB_CONCURRENCY": "1"})
    def test_raises_on_workers_equals_form(self, tmp_path, monkeypatch) -> None:
        """Reject ``--workers=2`` (equals form used by some launchers)."""
        monkeypatch.setattr("sys.argv", ["uvicorn", "elspeth.web.app:create_app", "--workers=2"])
        with pytest.raises(RuntimeError, match=r"--workers=2\) but is not supported"):
            create_app(_settings(tmp_path))

    @patch.dict("os.environ", {"WEB_CONCURRENCY": "1"})
    def test_raises_on_gunicorn_short_flag(self, tmp_path, monkeypatch) -> None:
        """Reject ``gunicorn -w 2`` (gunicorn's short form)."""
        monkeypatch.setattr("sys.argv", ["gunicorn", "elspeth.web.app:create_app", "-w", "2"])
        with pytest.raises(RuntimeError, match=r"-w 2\) but is not supported"):
            create_app(_settings(tmp_path))

    @patch.dict("os.environ", {"WEB_CONCURRENCY": "1"})
    def test_workers_one_space_form_accepted(self, tmp_path, monkeypatch) -> None:
        """``--workers 1`` is permitted — the guard only fires at > 1."""
        monkeypatch.setattr("sys.argv", ["uvicorn", "elspeth.web.app:create_app", "--workers", "1"])
        app = create_app(_settings(tmp_path))
        assert app is not None


class TestExecutionWiring:
    """Tests that create_app() wires execution routes."""

    def test_execution_routes_registered(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        route_paths = [route.path for route in app.routes if isinstance(route, (Route, WebSocketRoute, Mount))]
        assert "/api/sessions/{session_id}/validate" in route_paths
        assert "/api/sessions/{session_id}/execute" in route_paths
        assert "/api/runs/{run_id}" in route_paths
        assert "/api/runs/{run_id}/cancel" in route_paths
        assert "/ws/runs/{run_id}" in route_paths

    def test_session_runtime_preflight_honors_secret_wiring_allowlist(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-session-runtime-preflight-fingerprint")
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-session-runtime-preflight-secret")
        app = create_app(
            _settings(
                tmp_path,
                secret_wiring_allowlist=(
                    {
                        "secret": "OPENROUTER_API_KEY",
                        "component_type": "source",
                        "plugin": "csv",
                        "option_key": "api_key",
                    },
                ),
            )
        )
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="primary",
                options={"api_key": {"secret_ref": "OPENROUTER_API_KEY"}},
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )
        plugin_snapshot = app.state.plugin_snapshot_factory.for_user_id("alice")
        runtime_preflight = app.state.session_service._runtime_preflight

        assert runtime_preflight is not None
        result = runtime_preflight(state, "alice", "session-1", plugin_snapshot)

        secret_check = next(check for check in result.checks if check.name == "secret_refs")
        assert secret_check.passed is True
        assert all(error.error_code != "unauthorized_secret_ref" for error in result.errors)

    def test_session_runtime_preflight_keeps_empty_secret_wiring_allowlist_fail_closed(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-session-runtime-preflight-fingerprint")
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-session-runtime-preflight-secret")
        app = create_app(_settings(tmp_path))
        state = CompositionState(
            source=SourceSpec(
                plugin="csv",
                on_success="primary",
                options={"api_key": {"secret_ref": "OPENROUTER_API_KEY"}},
                on_validation_failure="discard",
            ),
            nodes=(),
            edges=(),
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )
        plugin_snapshot = app.state.plugin_snapshot_factory.for_user_id("alice")
        runtime_preflight = app.state.session_service._runtime_preflight

        assert runtime_preflight is not None
        result = runtime_preflight(state, "alice", "session-1", plugin_snapshot)

        secret_check = next(check for check in result.checks if check.name == "secret_refs")
        assert secret_check.passed is False
        assert [error.error_code for error in result.errors] == ["unauthorized_secret_ref"]


class TestSsoWiring:
    """A deployment whose profile is fully configured is wired for SSO at boot; anything less refuses closed."""

    @staticmethod
    def _vanguard_settings(tmp_path: Path, **overrides: object) -> WebSettings:
        base: dict[str, object] = {
            "auth_provider": "vanguard",
            "composer_boot_probe_enabled": False,
            "secret_key": "dev-secret",
            "sso_issuer": "https://idp.example.gov.au",
            "sso_client_id": "elspeth",
            "sso_client_secret": "s" * 40,
            "sso_transaction_secret": "t" * 40,
            "public_base_url": "https://elspeth.example.gov.au",
            "compartment_id": "example-compartment",
            "quota_default_tokens_per_day": 100_000,
            "quota_default_storage_bytes": 1_000_000,
            # Break-glass endpoints: no discovery request at startup, so the
            # test proves the wiring rather than a fake IdP.
            "sso_authorization_endpoint": "https://idp.example.gov.au/authorize",
            "sso_token_endpoint": "https://idp.example.gov.au/token",
            "sso_jwks_uri": "https://idp.example.gov.au/keys",
            "sso_userinfo_endpoint": "https://idp.example.gov.au/userinfo",
        }
        base.update(overrides)
        return _settings(tmp_path, **base)

    def test_a_configured_profile_makes_the_session_token_provider_the_bearer_authority(self, tmp_path) -> None:
        app = create_app(self._vanguard_settings(tmp_path))
        assert isinstance(app.state.auth_provider, SsoAuthProvider)
        assert isinstance(app.state.sso_wiring, SsoWiring)
        assert app.state.sso_wiring.token_issuer.audience == "https://elspeth.example.gov.au"

    @pytest.mark.asyncio
    async def test_lifespan_binds_the_runtime_and_the_config_publishes_the_start_url(self, tmp_path) -> None:
        app = create_app(self._vanguard_settings(tmp_path))
        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                runtime = app.state.sso
                assert isinstance(runtime, SsoRuntime)
                assert runtime.client.redirect_uri == "https://elspeth.example.gov.au/api/auth/sso/callback"
                assert runtime.client.start_url == "https://elspeth.example.gov.au/api/auth/sso/start"
                assert runtime.client.endpoints.jwks_uri == "https://idp.example.gov.au/keys"
                assert runtime.client.userinfo is True
                client = TestClient(app)
                config = client.get("/api/auth/config").json()
                assert config["provider"] == "vanguard"
                assert config["sso_start_url"] == "https://elspeth.example.gov.au/api/auth/sso/start"
                started = client.get("/api/auth/sso/start", follow_redirects=False)
                assert started.status_code == 302
                assert started.headers["location"].startswith("https://idp.example.gov.au/authorize?")

    @pytest.mark.asyncio
    async def test_lifespan_threads_the_profiles_algorithms_and_stale_bound_onto_the_validator(self, tmp_path) -> None:
        """The validator's algorithms come from the profile, its stale bound from settings.

        Both used to be threaded by ``create_app`` onto the deleted
        ``OIDCAuthProvider``/``EntraAuthProvider``, and were pinned per
        provider for oidc and entra. The seam moved to ``build_sso_runtime``,
        so the assertion moves with it: the profile's pinned algorithm tuple,
        never a value read from a token header, and the operator's
        ``jwks_max_stale_seconds`` rather than the default.

        Vanguard, not oidc/entra, because it is the profile this class already
        has a wired-settings helper for and the threading is profile-agnostic.
        ``test_sso_wiring.py`` covers the same validator without an app.
        """
        app = create_app(self._vanguard_settings(tmp_path, jwks_max_stale_seconds=12_345))
        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                validator = app.state.sso.validator
                assert validator._algorithms == get_profile("vanguard").id_token_algorithms
                assert validator._jwks_max_stale_seconds == 12_345

    def test_an_unwired_deployment_refuses_to_boot_and_names_its_missing_settings(self, tmp_path) -> None:
        """``create_app``'s total boundary: an IdP provider with no wiring cannot serve anyone.

        There is no legacy bearer path left to fall back to, so a non-local
        provider whose profile is not fully configured must fail at boot
        rather than accept requests it can never authenticate.

        No operator reaches this by configuration: ``WebSettings`` now
        enforces the same profile-required set that ``build_sso_wiring``
        reads, so a validly constructed settings object for a non-local
        provider is always wired. ``model_copy`` is how the test reaches the
        boundary -- it skips validation, which is exactly the mocked or
        corrupted settings object the arm exists to catch.
        """
        unwired = self._vanguard_settings(tmp_path).model_copy(update={"sso_client_id": None})

        with pytest.raises(RuntimeError, match="vanguard is not wired for single sign-on: missing sso_client_id"):
            create_app(unwired)


class TestLifespanShutdown:
    """Shutdown must await the execution-service drain path."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("supervision_source", "auth_fails", "engine_fails"),
        [
            (None, False, False),
            ("join", False, False),
            (None, True, False),
            ("join", True, False),
            ("join", False, True),
            ("join", True, True),
            ("request", True, True),
        ],
    )
    async def test_lifespan_preserves_each_original_when_supervision_and_finalizers_fail(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervision_source: str | None,
        auth_fails: bool,
        engine_fails: bool,
    ) -> None:
        calls: list[str] = []
        primary = ValueError("primary")
        supervision = RuntimeError("supervision")
        auth = OSError("auth")
        engine = AssertionError("engine")

        class Registry:
            def __init__(self, *, owner: object, recovery: object, loop: object) -> None:
                calls.append("registry")

            def seal(self) -> None:
                calls.append("seal")

        class Recovery:
            def start_monitor(self) -> None:
                calls.append("start_monitor")

            def request_shutdown(self) -> None:
                calls.append("request_shutdown")
                if supervision_source == "request":
                    raise supervision

            async def join_escalation(self) -> None:
                calls.append("join_escalation")
                if supervision_source == "join":
                    raise supervision

        class Watchdog:
            def assert_watching(self) -> None:
                calls.append("watching")

        class Audit:
            def start(self) -> None:
                calls.append("audit_start")

        @contextlib.asynccontextmanager
        async def service(_app: FastAPI):
            yield

        async def initialize_policy(_app: FastAPI) -> None:
            pass

        def finalize_auth() -> None:
            calls.append("auth")
            if auth_fails:
                raise auth

        def finalize_engine() -> None:
            calls.append("engine")
            if engine_fails:
                raise engine

        app = FastAPI()
        app.state.application_finalizer_owner = object()
        app.state.process_recovery = Recovery()
        app.state.process_watchdog = Watchdog()
        app.state.auth_audit_recorder = Audit()
        app.state._auth_audit_finalizer = finalize_auth
        app.state._session_engine_finalizer = finalize_engine
        monkeypatch.setattr(app_module, "ExecutionLeaseReleaseRegistry", Registry)
        monkeypatch.setattr(app_module, "_service_lifespan", service)
        monkeypatch.setattr(app_module, "_initialize_container_token_policy", initialize_policy)

        with pytest.raises(BaseException) as captured:
            async with lifespan(app):
                raise primary

        def leaves(error: BaseException) -> list[BaseException]:
            if isinstance(error, BaseExceptionGroup):
                return [leaf for child in error.exceptions for leaf in leaves(child)]
            return [error]

        expected = [primary]
        if supervision_source is not None:
            expected.append(supervision)
        if auth_fails:
            expected.append(auth)
        if engine_fails:
            expected.append(engine)
        actual = leaves(captured.value)
        assert len(actual) == len(expected)
        assert all(found is original for found, original in zip(actual, expected, strict=True))
        if supervision_source is None and not auth_fails and not engine_fails:
            assert captured.value is primary
        if supervision_source is not None and (auth_fails or engine_fails):
            assert isinstance(captured.value, BaseExceptionGroup)
            assert isinstance(captured.value.exceptions[0], BaseExceptionGroup)
            assert captured.value.exceptions[0].exceptions[0] is primary
            assert captured.value.exceptions[0].exceptions[1] is supervision
        assert calls[-2:] == ["auth", "engine"]
        assert calls.count("seal") == 2
        assert calls.count("request_shutdown") == 1
        assert calls.count("join_escalation") == (0 if supervision_source == "request" else 1)

    @pytest.mark.asyncio
    async def test_lifespan_retains_both_actual_cancellations_through_failed_finalizers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        serving = asyncio.Event()
        joining = asyncio.Event()
        observed: list[asyncio.CancelledError] = []
        finalizers: list[str] = []
        auth = OSError("auth finalizer")
        engine = RuntimeError("engine finalizer")

        class Registry:
            def __init__(self, *, owner: object, recovery: object, loop: object) -> None:
                pass

            def seal(self) -> None:
                pass

        class Recovery:
            def start_monitor(self) -> None:
                pass

            def request_shutdown(self) -> None:
                pass

            async def join_escalation(self) -> None:
                joining.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as original:
                    observed.append(original)
                    raise

        class Watchdog:
            def assert_watching(self) -> None:
                pass

        class Audit:
            def start(self) -> None:
                pass

        @contextlib.asynccontextmanager
        async def service(_app: FastAPI):
            yield

        def finalize_auth() -> None:
            finalizers.append("auth")
            raise auth

        def finalize_engine() -> None:
            finalizers.append("engine")
            raise engine

        app = FastAPI()
        app.state.application_finalizer_owner = object()
        app.state.process_recovery = Recovery()
        app.state.process_watchdog = Watchdog()
        app.state.auth_audit_recorder = Audit()
        app.state._auth_audit_finalizer = finalize_auth
        app.state._session_engine_finalizer = finalize_engine
        monkeypatch.setattr(app_module, "ExecutionLeaseReleaseRegistry", Registry)
        monkeypatch.setattr(app_module, "_service_lifespan", service)

        async def initialize_policy(_app: FastAPI) -> None:
            pass

        monkeypatch.setattr(app_module, "_initialize_container_token_policy", initialize_policy)

        async def run() -> None:
            async with lifespan(app):
                serving.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as original:
                    observed.append(original)
                    raise

        task = asyncio.create_task(run())
        await asyncio.wait_for(serving.wait(), timeout=5.0)
        task.cancel("first")
        await asyncio.wait_for(joining.wait(), timeout=5.0)
        task.cancel("second")
        with pytest.raises(BaseExceptionGroup) as captured:
            await task
        assert len(observed) == 2
        assert observed[0] is not observed[1]
        assert finalizers == ["auth", "engine"]
        outer = captured.value
        assert len(outer.exceptions) == 3
        inner = outer.exceptions[0]
        assert isinstance(inner, BaseExceptionGroup)
        assert inner.exceptions[0] is observed[0]
        assert inner.exceptions[1] is observed[1]
        assert outer.exceptions[1] is auth
        assert outer.exceptions[2] is engine

    @pytest.mark.asyncio
    async def test_lifespan_aborts_when_inline_custody_reconciliation_fails(self, monkeypatch, tmp_path) -> None:
        """The server must not serve while a custody journal is unresolved."""
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=False))

        async def _fail_reconciliation() -> None:
            raise OSError("inline custody journal unavailable")

        monkeypatch.setattr(app.state.blob_service, "reconcile_inline_custody_publications", _fail_reconciliation)
        with (
            _lifespan_clients(_StaticAsyncClient([])),
            pytest.raises(OSError, match="inline custody journal unavailable"),
        ):
            async with lifespan(app):
                pass

    @pytest.mark.asyncio
    async def test_lifespan_aborts_when_startup_orphan_sweep_fails(self, monkeypatch, tmp_path) -> None:
        """A server that cannot settle orphaned runs must not serve.

        The startup sweep has no catch: sessions would stay blocked by the
        active-run partial unique index and Landscape rows would stay pending
        reconciliation with no record that the sweep never ran, so any SQL/IO
        fault fails startup — same posture as the inline-custody
        reconciliation above.
        """
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=False))

        async def _fail_sweep(**_kwargs: object) -> list[RunRecord]:
            raise OperationalError("UPDATE runs", {}, Exception("db unavailable"))

        monkeypatch.setattr(app.state.session_service, "list_recoverable_run_records", _fail_sweep)
        with (
            _lifespan_clients(_StaticAsyncClient([])),
            pytest.raises(OperationalError),
        ):
            async with lifespan(app):
                pass

    @pytest.mark.asyncio
    async def test_lifespan_aborts_on_composer_config_rejection(self, monkeypatch, tmp_path) -> None:
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=True))
        app.state._session_engine_finalizer()
        finalizer_calls = 0

        def finalize_session_engine() -> None:
            nonlocal finalizer_calls
            finalizer_calls += 1

        app.state._session_engine_finalizer = finalize_session_engine
        counter = _RecordingCounter()
        latency = _RecordingHistogram()

        async def _reject_probe(_request: ComposerProbeRequest) -> bool:
            raise ComposerBootConfigError("composer sampling rejected")

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _reject_probe)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_COUNTER", counter)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_PROBE_LATENCY", latency)
        with (
            _lifespan_clients(_StaticAsyncClient([])),
            pytest.raises(ComposerBootConfigError, match="composer sampling rejected"),
        ):
            async with lifespan(app):
                pass

        assert len(counter.calls) == 1
        _, attributes = counter.calls[0]
        assert attributes["probe_status"] == "rejected"
        assert attributes["probed_model"] == "gpt-5.5"
        assert attributes["probed_surface"] == "loop_tools"
        assert len(latency.calls) == 1
        assert finalizer_calls == 1

    @pytest.mark.asyncio
    async def test_lifespan_skips_composer_probe_when_disabled(self, monkeypatch, tmp_path) -> None:
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=False))
        called = False

        async def _probe(_request: ComposerProbeRequest) -> bool:
            nonlocal called
            called = True
            return True

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _probe)
        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                pass

        assert called is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["required", "debug-when-unconfigured"])
    async def test_lifespan_real_sessionless_probe_reports_not_qualified(self, monkeypatch, tmp_path, mode: str) -> None:
        """Actual skipped verification reaches serving without claiming provider acceptance."""
        import elspeth.web.composer.boot_probe as boot_probe
        from elspeth.web.prompt_guard_config import PromptGuardSettings

        app = create_app(
            _settings(
                tmp_path,
                composer_boot_probe_enabled=True,
                composer_advisor_model="openrouter/z-ai/glm-5.3",
                composer_prompt_guard_mode=mode,
                composer_prompt_guard=PromptGuardSettings(
                    endpoint="https://primary-shield.example.test",
                    subscription_key="primary-shield-test-key",  # secret-scan: allow-this-line
                ),
                composer_advisor_prompt_guard=PromptGuardSettings(
                    endpoint="https://advisor-shield.example.test",
                    subscription_key="advisor-shield-test-key",  # secret-scan: allow-this-line
                ),
            )
        )
        counter = _RecordingCounter()
        latency = _RecordingHistogram()
        real_probe = boot_probe.probe_composer_config
        probed: list[tuple[str, str, bool | None]] = []
        sdk_calls: list[object] = []
        guard_calls: list[object] = []

        async def record_real_probe(request: ComposerProbeRequest) -> bool | None:
            result = await real_probe(request)
            probed.append((request.surface, request.role, result))
            return result

        async def forbid_sdk(**kwargs):
            sdk_calls.append(kwargs)
            raise AssertionError("sessionless startup called the model")

        async def forbid_guard(*args, **kwargs):
            guard_calls.append((args, kwargs))
            raise AssertionError("sessionless startup called Prompt Shields")

        def forbid_guard_plan(*args, **kwargs):
            guard_calls.append((args, kwargs))
            raise AssertionError("sessionless startup planned a Prompt Shields request")

        monkeypatch.setattr(boot_probe, "probe_composer_config", record_real_probe)
        monkeypatch.setattr("litellm.acompletion", forbid_sdk)
        monkeypatch.setattr("elspeth.web.composer.prompt_guard_clients.AzurePromptGuardClient.plan_calls", forbid_guard_plan)
        monkeypatch.setattr("elspeth.web.composer.prompt_guard_clients.AzurePromptGuardClient.inspect_call", forbid_guard)
        monkeypatch.setattr("elspeth.web.composer.provider_gateway.enforce_prompt_guard", forbid_guard)
        monkeypatch.setattr(app_module, "_COMPOSER_BOOT_CONFIG_COUNTER", counter)
        monkeypatch.setattr(app_module, "_COMPOSER_BOOT_CONFIG_PROBE_LATENCY", latency)
        reached_serving = False

        with (
            capture_logs() as logs,
            _lifespan_clients(_StaticAsyncClient([])),
        ):
            async with lifespan(app):
                reached_serving = True

        surfaces = ["loop_tools", "planner_tools", "hatch_terminal", "advisor"]
        roles = ["planner", "planner", "planner", "advisor"]
        status = "skipped_no_durable_guard_audit"
        assert reached_serving
        assert probed == list(zip(surfaces, roles, [None] * 4, strict=True))
        assert sdk_calls == guard_calls == []
        warnings = [entry for entry in logs if entry["event"] == "composer_boot_probe_not_qualified"]
        assert [entry["probed_surface"] for entry in warnings] == surfaces
        assert [entry["probed_role"] for entry in warnings] == roles
        assert [entry["mode"] for entry in warnings] == [mode] * 4
        assert {entry["reason"] for entry in warnings} == {
            "No durable lifecycle prompt-guard audit sink is available for sessionless probes."
        }
        outcomes = [entry for entry in logs if entry["event"] == "composer_boot_probe_outcome"]
        assert [(entry["probed_surface"], entry["probed_role"], entry["probe_status"]) for entry in outcomes] == list(
            zip(surfaces, roles, [status] * 4, strict=True)
        )
        assert [amount for amount, _attributes in counter.calls] == [1] * 4
        attributes = [attrs for _amount, attrs in counter.calls]
        assert [(attrs["probed_surface"], attrs["probe_status"]) for attrs in attributes] == list(zip(surfaces, [status] * 4, strict=True))
        assert [attrs for _value, attrs in latency.calls] == attributes
        assert all(type(value) is int and value >= 0 for value, _attrs in latency.calls)
        assert not any(entry["event"] == "composer_boot_probe_transient_failure" for entry in logs)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("terminal", [False, True])
    async def test_lifespan_recovers_terminal_truth_and_defers_live_landscape_leader(self, tmp_path, terminal) -> None:
        app = create_app(
            _settings(
                tmp_path,
                composer_boot_probe_enabled=False,
                orphan_run_check_interval_seconds=3600,
            )
        )
        session_service = app.state.session_service
        with app.state.session_engine.begin() as conn:
            ensure_test_identity(conn, identity_id="alice")
        session = await session_service.create_session("alice", "Pipeline", "local")
        state = await _save_session_seed_state(session_service, session.id)
        authority = session_service.session_operation_authority
        execute_context = authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=session_service.session_operation_owner_instance_id,
            lease_seconds=session_service.session_operation_lease_seconds,
        )
        try:
            web_run = await session_service.create_run(
                session.id,
                state.id,
                session_operation_context=execute_context,
            )
            landscape_run_id = str(web_run.id)
            await session_service.update_run_status(
                web_run.id,
                "running",
                landscape_run_id=landscape_run_id,
                session_operation_context=execute_context,
            )
        finally:
            authority.release(execute_context)

        with LandscapeDB.from_url(app.state.settings.get_landscape_url()) as db:
            repositories = RecorderFactory(db)
            repositories.run_lifecycle.begin_run(
                config={},
                canonical_version="v1",
                run_id=landscape_run_id,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
            if terminal:
                from tests.fixtures.landscape import leader_coordination_token

                repositories.run_lifecycle.complete_run(
                    RunStatus.EMPTY, coordination_token=leader_coordination_token(repositories, landscape_run_id)
                )

        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                pass

        updated_web_run = _read_run_after_shutdown(app.state.settings, session_service, web_run.id)
        assert updated_web_run.status == ("empty" if terminal else "running")
        assert (updated_web_run.finished_at is not None) == terminal
        assert updated_web_run.error is None

        with LandscapeDB.from_url(app.state.settings.get_landscape_url()) as db:
            landscape_run = RecorderFactory(db).run_lifecycle.get_run(landscape_run_id)

        assert landscape_run is not None
        assert landscape_run.status == (RunStatus.EMPTY if terminal else RunStatus.RUNNING)
        assert (landscape_run.completed_at is not None) == terminal

    @pytest.mark.asyncio
    async def test_lifespan_marks_legacy_missing_baseline_recovery_required(self, tmp_path) -> None:
        app = create_app(
            _settings(
                tmp_path,
                composer_boot_probe_enabled=False,
                orphan_run_check_interval_seconds=3600,
            )
        )
        service = app.state.session_service
        with app.state.session_engine.begin() as conn:
            ensure_test_identity(conn, identity_id="alice")
        session = await service.create_session("alice", "Pipeline", "local")
        state = await _save_session_seed_state(service, session.id)
        authority = service.session_operation_authority
        execute_context = authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
        try:
            web_run = await service.create_run(
                session.id,
                state.id,
                session_operation_context=execute_context,
            )
            await service.update_run_status(
                web_run.id,
                "running",
                landscape_run_id="RAW_ABSENT_ANCHOR_SENTINEL",
                session_operation_context=execute_context,
            )
        finally:
            authority.release(execute_context)

        with (
            capture_logs() as logs,
            _lifespan_clients(_StaticAsyncClient([])),
        ):
            async with lifespan(app):
                pass

        updated = _read_run_after_shutdown(app.state.settings, service, web_run.id)
        assert updated.status == "running"
        assert updated.saga_state.value == "recovery_required"
        assert updated.recovery_required_reason.value == "missing_baseline"
        events = [entry for entry in logs if entry.get("event") == "orphan_landscape_run_absent"]
        assert events == []
        assert "RAW_ABSENT_ANCHOR_SENTINEL" not in repr(events)

    @pytest.mark.asyncio
    async def test_lifespan_legacy_pending_admission_requires_recovery_without_cancellation(self, tmp_path) -> None:
        app = create_app(
            _settings(
                tmp_path,
                composer_boot_probe_enabled=False,
                orphan_run_check_interval_seconds=3600,
            )
        )
        service = app.state.session_service
        with app.state.session_engine.begin() as conn:
            ensure_test_identity(conn, identity_id="alice")
        session = await service.create_session("alice", "Pipeline", "local")
        state = await _save_session_seed_state(service, session.id)
        authority = service.session_operation_authority
        execute_context = authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
        try:
            web_run = await service.create_run(
                session.id,
                state.id,
                session_operation_context=execute_context,
            )
        finally:
            authority.release(execute_context)

        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                pass
        updated = _read_run_after_shutdown(app.state.settings, service, web_run.id)
        assert updated.status == "pending"
        assert updated.saga_state.value == "recovery_required"
        assert updated.recovery_required_reason.value == "missing_baseline"

    @pytest.mark.asyncio
    async def test_marker_failure_after_landscape_completion_retries_idempotently(self, tmp_path, monkeypatch) -> None:
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=False))
        service = app.state.session_service
        with app.state.session_engine.begin() as conn:
            ensure_test_identity(conn, identity_id="alice")
        session = await service.create_session("alice", "Pipeline", "local")
        state = await _save_session_seed_state(service, session.id)
        landscape_run_id = "landscape-marker-retry"
        authority = service.session_operation_authority
        execute_context = authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.EXECUTE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
        try:
            web_run = await service.create_run(
                session.id,
                state.id,
                session_operation_context=execute_context,
            )
            await service.update_run_status(
                web_run.id,
                "running",
                landscape_run_id=landscape_run_id,
                session_operation_context=execute_context,
            )
        finally:
            authority.release(execute_context)
        with LandscapeDB.from_url(app.state.settings.get_landscape_url()) as db:
            RecorderFactory(db).run_lifecycle.begin_run(
                config={},
                canonical_version="v1",
                run_id=landscape_run_id,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
            expire_leader_seat(db, landscape_run_id)
        await service.cancel_all_orphaned_run_records(reason=f"startup reason {LANDSCAPE_RECONCILIATION_PENDING_SUFFIX}")
        service_type = type(service)
        original_mark = service_type.mark_landscape_reconciliation_outcomes

        async def fail_mark(self, **_kwargs: object) -> None:
            raise OperationalError("UPDATE runs", {}, Exception("RAW_DB_SENTINEL"))

        monkeypatch.setattr(service_type, "mark_landscape_reconciliation_outcomes", fail_mark)
        with pytest.raises(OperationalError):
            await app_module._reconcile_pending_landscape_runs(
                service,
                app.state.settings.get_landscape_url(),
                create_tables=True,
            )
        assert [row.id for row in await service.list_pending_landscape_reconciliations()] == [web_run.id]
        with LandscapeDB.from_url(app.state.settings.get_landscape_url()) as db:
            assert RecorderFactory(db).run_lifecycle.get_run(landscape_run_id).status == RunStatus.INTERRUPTED

        monkeypatch.setattr(service_type, "mark_landscape_reconciliation_outcomes", original_mark)
        await app_module._reconcile_pending_landscape_runs(
            service,
            app.state.settings.get_landscape_url(),
            create_tables=True,
        )
        updated = await service.get_run(web_run.id)
        assert updated.error is not None
        assert updated.error.endswith(LANDSCAPE_RECONCILIATION_COMPLETE_SUFFIX)

    @pytest.mark.asyncio
    async def test_lifespan_emits_composer_boot_config_attributes(self, monkeypatch, tmp_path) -> None:
        app = create_app(
            _settings(
                tmp_path,
                composer_boot_probe_enabled=True,
                composer_temperature=0.0,
                composer_seed=42,
                composer_advisor_model="anthropic/claude-sonnet-4-6",
            )
        )
        probed_models: list[str] = []
        counter = _RecordingCounter()
        latency = _RecordingHistogram()

        async def _probe(request: ComposerProbeRequest) -> bool:
            probed_models.append(request.model)
            return True

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _probe)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_COUNTER", counter)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_PROBE_LATENCY", latency)

        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                pass

        assert probed_models == ["gpt-5.5", "gpt-5.5", "anthropic/claude-sonnet-4-6"]
        assert len(counter.calls) == 3
        assert len(latency.calls) == 3
        counter_attributes = [attributes for _amount, attributes in counter.calls]
        assert [attrs["probed_model"] for attrs in counter_attributes] == probed_models
        assert [attrs["probed_role"] for attrs in counter_attributes] == ["planner", "planner", "advisor"]
        assert [attrs["probed_surface"] for attrs in counter_attributes] == ["loop_tools", "planner_tools", "advisor"]
        assert [attrs["structured_output"] for attrs in counter_attributes] == [False, False, True]
        for attributes in counter_attributes:
            assert attributes["composer_model"] == "gpt-5.5"
            assert attributes["composer_temperature"] == "0.0"
            assert attributes["composer_seed"] == "42"
            assert attributes["composer_advisor_model"] == "anthropic/claude-sonnet-4-6"
            assert attributes["probe_status"] == "success"
        for value, attributes in latency.calls:
            assert type(value) is int
            assert attributes["probe_status"] == "success"

    @pytest.mark.asyncio
    async def test_lifespan_probes_each_role_against_its_own_endpoint(self, monkeypatch, tmp_path) -> None:
        """Phase 3 Task 2: each role probes ITS OWN configured endpoint — a
        misconfigured custom endpoint must fail boot, not a user's first turn.
        The primary and advisor endpoints are deliberately different here to
        prove there is no cross-role mixup.
        """
        app = create_app(
            _settings(
                tmp_path,
                composer_boot_probe_enabled=True,
                composer_endpoint_base_url="https://primary-gateway.example.test/v1",
                composer_endpoint_api_key="primary-bearer-token",  # secret-scan: allow-this-line
                composer_advisor_endpoint_base_url="https://advisor-gateway.example.test/v1",
                composer_advisor_endpoint_api_key="advisor-bearer-token",  # secret-scan: allow-this-line
                composer_advisor_model="gpt-5.5",
                composer_allow_same_advisor_model=True,
                composer_advisor_max_completion_tokens=8192,
                composer_advisor_reasoning_effort="low",
            )
        )
        probed: list[ComposerProbeRequest] = []
        counter = _RecordingCounter()
        latency = _RecordingHistogram()

        async def _probe(request: ComposerProbeRequest) -> bool:
            probed.append(request)
            return True

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _probe)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_COUNTER", counter)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_PROBE_LATENCY", latency)

        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                pass

        assert [request.surface for request in probed] == ["loop_tools", "planner_tools", "advisor"]
        loop_request, planner_request, advisor_request = probed
        for primary_request in (loop_request, planner_request):
            assert primary_request.role == "planner"
            assert primary_request.kwargs["model"] == "gpt-5.5"
            assert primary_request.kwargs["api_base"] == "https://primary-gateway.example.test/v1"
            assert primary_request.kwargs["api_key"] == "primary-bearer-token"  # secret-scan: allow-this-line
        assert advisor_request.role == "advisor"
        assert advisor_request.kwargs["model"] == "gpt-5.5"
        assert advisor_request.kwargs["max_tokens"] == 8192
        assert advisor_request.kwargs["api_base"] == "https://advisor-gateway.example.test/v1"
        assert advisor_request.kwargs["api_key"] == "advisor-bearer-token"  # secret-scan: allow-this-line

    @pytest.mark.asyncio
    async def test_lifespan_probe_omits_endpoint_kwargs_when_unset(self, monkeypatch, tmp_path) -> None:
        app = create_app(
            _settings(
                tmp_path,
                composer_boot_probe_enabled=True,
                composer_advisor_model="anthropic/claude-sonnet-4-6",
            )
        )
        probed: list[ComposerProbeRequest] = []
        counter = _RecordingCounter()
        latency = _RecordingHistogram()

        async def _probe(request: ComposerProbeRequest) -> bool:
            probed.append(request)
            return True

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _probe)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_COUNTER", counter)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_PROBE_LATENCY", latency)

        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                pass

        assert len(probed) == 3
        for request in probed:
            assert "api_base" not in request.kwargs
            assert "api_key" not in request.kwargs

    @pytest.mark.asyncio
    async def test_lifespan_caps_planner_probes_inside_one_shared_deadline(self, monkeypatch, tmp_path) -> None:
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=True))
        surfaces: list[str] = []

        async def _probe(request: ComposerProbeRequest) -> bool:
            surfaces.append(request.surface)
            return True

        real_wait_for = asyncio.wait_for
        timeouts: list[float] = []

        async def _wait_with_delay(awaitable: Awaitable[bool], *, timeout: float) -> bool:
            timeouts.append(timeout)
            if len(timeouts) == 1:
                await asyncio.sleep(0.1)
            return await real_wait_for(awaitable, timeout=timeout)

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _probe)
        with (
            _lifespan_clients(_StaticAsyncClient([])),
            patch("elspeth.web.app.asyncio.wait_for", new=_wait_with_delay),
        ):
            async with lifespan(app):
                pass

        assert surfaces == ["loop_tools", "planner_tools", "advisor"]
        assert timeouts[:2] == [5.0, 5.0]
        # The first probe consumed at least 0.1 seconds of the shared deadline.
        # A fresh 45-second advisor timeout would fail this control.
        assert len(timeouts) == 3
        assert 0 < timeouts[2] < 44.95

    @pytest.mark.asyncio
    async def test_lifespan_caps_three_planner_role_probes_on_a_forwarding_hatch(self, monkeypatch, tmp_path) -> None:
        """S1 T8 / D9: an OpenRouter advisor adds ``hatch_terminal``, a planner-role probe with the 5 s cap.

        Control: order the hatch after the advisor and the surface order goes red.
        """
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=True, composer_advisor_model="openrouter/z-ai/glm-5.3"))
        surfaces: list[str] = []

        async def _probe(request: ComposerProbeRequest) -> bool:
            surfaces.append(request.surface)
            return True

        real_wait_for = asyncio.wait_for
        timeouts: list[float] = []

        async def _wait_with_delay(awaitable: Awaitable[bool], *, timeout: float) -> bool:
            timeouts.append(timeout)
            if len(timeouts) == 1:
                await asyncio.sleep(0.1)
            return await real_wait_for(awaitable, timeout=timeout)

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _probe)
        with (
            _lifespan_clients(_StaticAsyncClient([])),
            patch("elspeth.web.app.asyncio.wait_for", new=_wait_with_delay),
        ):
            async with lifespan(app):
                pass

        assert surfaces == ["loop_tools", "planner_tools", "hatch_terminal", "advisor"]
        # Every planner-role probe is capped at min(remaining, 5 s); the
        # advisor gets what is left after the first probe's controlled delay.
        assert timeouts[:3] == [5.0, 5.0, 5.0]
        assert len(timeouts) == 4
        assert 0 < timeouts[3] < 44.95

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rejected_surface", ["hatch_terminal", "planner_tools", "loop_tools", "advisor"])
    async def test_hatch_terminal_rejection_is_nonfatal(self, monkeypatch, tmp_path, rejected_surface: str) -> None:
        """Ruling 8 (b): a ``hatch_terminal`` 400 is logged and boot continues; every other surface's 400 stays fatal.

        Control: drop the surface check so every 400 is non-fatal, and the
        ``planner_tools`` case goes red.
        """
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=True, composer_advisor_model="openrouter/z-ai/glm-5.3"))
        counter = _RecordingCounter()
        latency = _RecordingHistogram()
        sent: list[str] = []

        async def _probe(request: ComposerProbeRequest) -> bool:
            sent.append(request.surface)
            if request.surface == rejected_surface:
                raise ComposerBootConfigError(
                    f"composer {request.role} boot request rejected by {request.model}: surface={request.surface}"
                )
            return True

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _probe)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_COUNTER", counter)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_PROBE_LATENCY", latency)

        if rejected_surface == "hatch_terminal":
            with (
                capture_logs() as logs,
                _lifespan_clients(_StaticAsyncClient([])),
            ):
                async with lifespan(app):
                    pass
            assert sent == ["loop_tools", "planner_tools", "hatch_terminal", "advisor"]
            statuses = {attributes["probed_surface"]: attributes["probe_status"] for _amount, attributes in counter.calls}
            assert statuses == {"loop_tools": "success", "planner_tools": "success", "hatch_terminal": "rejected", "advisor": "success"}
            [event] = [entry for entry in logs if entry["event"] == "composer_boot_probe_rejected_nonfatal"]
            assert event["probed_surface"] == "hatch_terminal"
            assert event["probed_role"] == "planner"
            assert event["model"] == "openrouter/z-ai/glm-5.3"
            expected_tools = planner_tool_definitions(dialect=ToolContractDialect.OPENAI_STRICT)
            assert (event["tool_count"], event["strict_true_count"], event["strict_false_count"], event["strict_key_omitted"]) == (
                len(expected_tools),
                sum(tool["function"].get("strict") is True for tool in expected_tools),
                sum(tool["function"].get("strict") is False for tool in expected_tools),
                sum("strict" not in tool["function"] for tool in expected_tools),
            )
            assert "hatch" in event["action"]
            assert "rejected by" not in repr(event)
        else:
            with (
                _lifespan_clients(_StaticAsyncClient([])),
                pytest.raises(ComposerBootConfigError, match=f"surface={rejected_surface}"),
            ):
                async with lifespan(app):
                    pass
            assert sent[-1] == rejected_surface
            assert [attributes["probe_status"] for _amount, attributes in counter.calls][-1] == "rejected"

    def test_composer_boot_probe_deadline_fits_the_startup_contract(self) -> None:
        """The probes run before uvicorn binds, so they spend the 150 s startup contract.

        The contract is read from its sources, so a shrunken startup window
        turns this red. The control shows the same check rejects a deadline
        past the budget.
        """
        import re

        import elspeth.web.app as app_module

        root = Path(__file__).resolve().parents[3]
        bicep = (root / "deploy/azure-container-apps/workload.bicep").read_text(encoding="utf-8")
        startup = re.search(r"type: 'Startup'.*?periodSeconds: (\d+).*?failureThreshold: (\d+)", bicep, re.S)
        assert startup is not None
        aca_startup_seconds = int(startup.group(1)) * int(startup.group(2))
        runbook = (root / "docs/runbooks/aws-ecs-deployment.md").read_text(encoding="utf-8")
        ecs_start_period = re.search(r'"startPeriod": (\d+)', runbook)
        assert ecs_start_period is not None
        assert aca_startup_seconds == int(ecs_start_period.group(1)) == 150
        assert "approximately 90-second" in runbook
        assert app_module._BOOT_PROVIDER_PROBE_BUDGET_SECONDS == 150 - 90

        # The catalog prime runs first, bounded by its own total deadline
        # (httpx's connect/read timeouts are per operation, so they do not
        # bound a trickling response; see the slow-drip test).
        catalog_prime = app_module._OPENROUTER_CATALOG_PRIME_DEADLINE_SECONDS
        assert catalog_prime == 10.0

        def fits(deadline: float) -> bool:
            return deadline + catalog_prime <= app_module._BOOT_PROVIDER_PROBE_BUDGET_SECONDS

        assert app_module._COMPOSER_BOOT_PROBE_DEADLINE_SECONDS == 45.0
        assert app_module._COMPOSER_PLANNER_BOOT_PROBE_TIMEOUT_SECONDS == 5.0
        assert fits(app_module._COMPOSER_BOOT_PROBE_DEADLINE_SECONDS)
        # Control: today's pre-S0 worst case (planner 5 s + advisor 60 s) does not fit.
        assert not fits(5.0 + 60.0)
        assert not fits(app_module._BOOT_PROVIDER_PROBE_BUDGET_SECONDS)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("deadline", "expected_timeouts", "expected_failure_classes"),
        [
            # The advisor's remainder (0.25) is above the planner cap (0.125),
            # so capping the advisor too changes the vector.
            pytest.param(0.5, [0.125, 0.125, 0.25], ["TimeoutError"] * 3, id="advisor_gets_the_remainder"),
            # The second planner request enters with less than the cap left and
            # is granted only that; the advisor then finds the deadline spent.
            pytest.param(
                0.1875,
                [0.125, 0.0625],
                ["TimeoutError", "TimeoutError", "SharedDeadlineExhausted"],
                id="planner_gets_less_than_the_cap",
            ),
        ],
    )
    async def test_lifespan_records_transient_failure_when_composer_probe_times_out(
        self,
        monkeypatch,
        tmp_path,
        deadline: float,
        expected_timeouts: list[float],
        expected_failure_classes: list[str],
    ) -> None:
        """Hanging probes time out as nonfatal transient failures, inside one shared deadline.

        Worst-case probe time is the shared deadline, not a sum of per-request
        timeouts. The budget clock advances only by the timeout each hanging
        probe was granted, so host load cannot spend the deadline. The values
        are dyadic, so the deadline arithmetic is exact.
        """
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=True))
        counter = _RecordingCounter()
        latency = _RecordingHistogram()
        cancelled: list[str] = []
        probe_clock = [100.0]

        async def _hanging_probe(request: ComposerProbeRequest) -> bool:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(request.surface)
                # The most recent wait_for call is this probe's own.
                probe_clock[0] += wait_for.call_args.kwargs["timeout"]
            return True

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _hanging_probe)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_COUNTER", counter)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_PROBE_LATENCY", latency)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_PROBE_DEADLINE_SECONDS", deadline)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_PLANNER_BOOT_PROBE_TIMEOUT_SECONDS", 0.125)
        monkeypatch.setattr(app_module, "_composer_boot_probe_time", lambda _loop: probe_clock[0])

        async def _enter_and_exit_lifespan() -> None:
            async with lifespan(app):
                pass

        with (
            capture_logs() as logs,
            _lifespan_clients(_StaticAsyncClient([])),
            patch("elspeth.web.app.asyncio.wait_for", wraps=asyncio.wait_for) as wait_for,
        ):
            await asyncio.wait_for(_enter_and_exit_lifespan(), timeout=5.0)

        timeouts = [call.kwargs["timeout"] for call in wait_for.call_args_list if call.kwargs["timeout"] != 5.0]
        # Planner requests get min(remaining, cap); the advisor gets what remains.
        assert timeouts == expected_timeouts
        # Every request sent fits inside the one deadline.
        assert sum(timeouts) == deadline
        assert cancelled == ["loop_tools", "planner_tools", "advisor"][: len(expected_timeouts)]
        assert [attributes["probe_status"] for _amount, attributes in counter.calls] == ["transient_failure"] * 3
        assert len(latency.calls) == 3
        warnings = [entry for entry in logs if entry["event"] == "composer_boot_probe_transient_failure"]
        assert [warning["probed_surface"] for warning in warnings] == ["loop_tools", "planner_tools", "advisor"]
        assert [warning["failure_class"] for warning in warnings] == expected_failure_classes
        for warning in warnings[:2]:
            assert "structured_output_conformance_verified" not in warning
            assert "tool schemas unverified at boot" in warning["action"]
        assert warnings[2].get("structured_output_conformance_verified") is False
        assert "structured-output conformance was not verified this boot" in warnings[2]["action"]

    @pytest.mark.asyncio
    async def test_lifespan_sends_nothing_once_the_shared_deadline_is_spent(self, monkeypatch, tmp_path) -> None:
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=True))
        counter = _RecordingCounter()
        latency = _RecordingHistogram()
        sent: list[str] = []

        async def _probe(request: ComposerProbeRequest) -> bool:
            sent.append(request.surface)
            return True

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _probe)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_COUNTER", counter)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_PROBE_LATENCY", latency)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_PROBE_DEADLINE_SECONDS", 0.0)

        with (
            capture_logs() as logs,
            _lifespan_clients(_StaticAsyncClient([])),
        ):
            async with lifespan(app):
                pass

        assert sent == []
        assert [attributes["probe_status"] for _amount, attributes in counter.calls] == ["transient_failure"] * 3
        assert len(latency.calls) == 3
        warnings = [entry for entry in logs if entry["event"] == "composer_boot_probe_transient_failure"]
        assert [warning["failure_class"] for warning in warnings] == ["SharedDeadlineExhausted"] * 3
        assert [warning["probed_surface"] for warning in warnings] == ["loop_tools", "planner_tools", "advisor"]

    @pytest.mark.asyncio
    async def test_lifespan_logs_an_unproven_thinking_route_on_success(self, monkeypatch, tmp_path) -> None:
        app = create_app(
            _settings(
                tmp_path,
                composer_boot_probe_enabled=True,
                composer_model="anthropic/claude-opus-4-6",
                composer_discovery_reasoning_effort="low",
            )
        )

        async def _probe(_request: ComposerProbeRequest) -> bool:
            return True

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _probe)
        with (
            capture_logs() as logs,
            _lifespan_clients(_StaticAsyncClient([])),
        ):
            async with lifespan(app):
                pass

        unproven = [entry for entry in logs if entry["event"] == "composer_boot_probe_thinking_route_unproven"]
        assert [entry["probed_surface"] for entry in unproven] == ["loop_tools"]
        assert unproven[0]["max_tokens"] == 16

    @pytest.mark.asyncio
    async def test_lifespan_records_local_error_when_composer_probe_raises_programmer_error(self, monkeypatch, tmp_path) -> None:
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=True))
        counter = _RecordingCounter()
        latency = _RecordingHistogram()

        async def _buggy_probe(_request: ComposerProbeRequest) -> bool:
            raise TypeError("signature drift")

        monkeypatch.setattr("elspeth.web.composer.boot_probe.probe_composer_config", _buggy_probe)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_COUNTER", counter)
        monkeypatch.setattr("elspeth.web.app._COMPOSER_BOOT_CONFIG_PROBE_LATENCY", latency)

        with (
            _lifespan_clients(_StaticAsyncClient([])),
            pytest.raises(TypeError, match="signature drift"),
        ):
            async with lifespan(app):
                pass

        assert len(counter.calls) == 1
        _, attributes = counter.calls[0]
        assert attributes["probe_status"] == "local_error"
        assert attributes["probed_model"] == "gpt-5.5"
        assert len(latency.calls) == 1

    @pytest.mark.asyncio
    async def test_lifespan_propagates_catalog_client_context_failure(self, tmp_path) -> None:
        """Outer HTTP-client construction failures are startup failures, not fallback decisions.

        The catalog prime is gated on OpenRouter being a configured LLM
        provider (elspeth-c67ba40e4a), so the deployment must bind an
        ``openrouter`` profile for the probe client to be constructed at
        all — without one the prime (and this failure mode) never runs.
        """
        app = create_app(
            _settings(
                tmp_path,
                llm_profiles={
                    "tutorial": {
                        "provider": "openrouter",
                        "model": "openai/gpt-5-mini",
                        "credential_scope": "server",
                        "credential_ref": "OPENROUTER_API_KEY",
                    }
                },
                default_llm_profile="tutorial",
            )
        )

        with (
            _lifespan_clients(_EnteringAsyncClientRaises()),
            pytest.raises(OSError, match="catalog client context failed"),
        ):
            async with lifespan(app):
                pass

    @pytest.mark.asyncio
    async def test_lifespan_awaits_execution_service_shutdown(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=False))
        fake_operator_telemetry = _RecordingOperatorTelemetry()
        app.state.operator_telemetry = fake_operator_telemetry
        original_shutdown = ExecutionServiceImpl.shutdown
        shutdown_calls = 0

        async def observe_shutdown(service: ExecutionServiceImpl) -> None:
            nonlocal shutdown_calls
            shutdown_calls += 1
            await original_shutdown(service)

        with patch.object(ExecutionServiceImpl, "shutdown", observe_shutdown):
            async with lifespan(app):
                pass

        assert shutdown_calls == 1
        assert app.state.execution_lease_release_registry.executor_join_succeeded
        assert fake_operator_telemetry.shutdown_calls == 1

    @pytest.mark.asyncio
    async def test_fatal_periodic_cleanup_requests_recovery_and_preserves_shutdown(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
    ) -> None:
        """A dead required sweeper must stop serving and cannot skip teardown."""
        app = create_app(
            _settings(tmp_path, composer_boot_probe_enabled=False),
            process_watchdog_factory=OwnedTestProcessWatchdog,
        )
        watchdog = app.state.process_watchdog
        assert isinstance(watchdog, OwnedTestProcessWatchdog)
        fake_operator_telemetry = _RecordingOperatorTelemetry()
        app.state.operator_telemetry = fake_operator_telemetry
        original_shutdown = ExecutionServiceImpl.shutdown
        shutdown_calls = 0

        async def observe_shutdown(service: ExecutionServiceImpl) -> None:
            nonlocal shutdown_calls
            shutdown_calls += 1
            await original_shutdown(service)

        cleanup_failed = asyncio.Event()

        async def fatal_cleanup(*_args: object, **_kwargs: object) -> None:
            cleanup_failed.set()
            raise OSError("orphan cleanup storage unavailable")

        monkeypatch.setattr(app_module, "_periodic_orphan_cleanup", fatal_cleanup)
        with (
            patch.object(ExecutionServiceImpl, "shutdown", observe_shutdown),
            pytest.raises(OSError, match="orphan cleanup storage unavailable"),
        ):
            async with lifespan(app):
                await asyncio.wait_for(cleanup_failed.wait(), timeout=5.0)
                async with asyncio.timeout(5.0):
                    while RecoveryReason.REQUIRED_WORKER_LOST not in watchdog.reasons:
                        await asyncio.sleep(0.01)
                assert app.state.instance_draining.is_set()
                assert shutdown_calls == 0
        assert shutdown_calls == 1
        assert app.state.execution_lease_release_registry.executor_join_succeeded
        assert fake_operator_telemetry.shutdown_calls == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("deployment_target", "state_mode", "expected_create_tables"),
        [
            ("default", "sqlite-single", True),
            ("docker-compose", "sqlite-single", True),
            ("linux-systemd", "sqlite-single", True),
            ("default", "external-postgresql", False),
            ("docker-compose", "external-postgresql", False),
            ("linux-systemd", "external-postgresql", False),
            ("aws-ecs", "external-postgresql", False),
            ("azure-container-apps", "external-postgresql", False),
            ("kubernetes", "external-postgresql", False),
        ],
    )
    async def test_lifespan_forwards_orphan_reconciliation_schema_creation_policy(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        deployment_target: str,
        state_mode: str,
        expected_create_tables: bool,
    ) -> None:
        base_dir = tmp_path / deployment_target / "base"
        app = create_app(_settings(base_dir, composer_boot_probe_enabled=False))
        _use_provisioned_landscape(app, monkeypatch, url=app.state.settings.get_landscape_url())
        if state_mode == "external-postgresql":
            app.state.settings = _external_settings(
                tmp_path / deployment_target / "runtime",
                deployment_target,
                composer_boot_probe_enabled=False,
            )
        else:
            app.state.settings = _settings(
                tmp_path / deployment_target / "runtime",
                deployment_target=deployment_target,
                deployment_state_mode=state_mode,
                composer_boot_probe_enabled=False,
            )
        app.state.deployment_state_mode = state_mode

        one_shot_calls: list[bool] = []
        periodic_calls: list[bool] = []
        audit_engines: list[object] = []
        periodic_started = asyncio.Event()

        coordinator_type = app_module.RunRecoveryCoordinator

        def coordinator(*args, create_tables: bool, audit_engine: object, **kwargs):
            one_shot_calls.append(create_tables)
            audit_engines.append(audit_engine)
            return coordinator_type(*args, create_tables=create_tables, audit_engine=audit_engine, **kwargs)

        async def periodic(*_args: object, create_tables: bool, **_kwargs: object) -> None:
            periodic_calls.append(create_tables)
            periodic_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(app_module, "RunRecoveryCoordinator", coordinator)
        monkeypatch.setattr(app_module, "_periodic_orphan_cleanup", periodic)

        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                await asyncio.wait_for(periodic_started.wait(), timeout=5.0)
                assert app.state.share_grants.policy.reopen_policy.shared is (state_mode == "external-postgresql")
                # The recovery pass judges a failed observation with the engine of
                # the audit database this process keeps open.
                assert audit_engines == [app.state.share_grants.db.engine]

        assert one_shot_calls == [expected_create_tables]
        assert periodic_calls == [expected_create_tables]


class TestSettingsFromEnv:
    """Tests for settings_from_env() environment variable parsing."""

    @pytest.fixture(autouse=True)
    def _set_composer_env(self, monkeypatch) -> None:
        """Provide required composer fields via env vars for settings_from_env()."""
        monkeypatch.setenv("ELSPETH_WEB__COMPOSER_MAX_COMPOSITION_TURNS", "15")
        monkeypatch.setenv("ELSPETH_WEB__COMPOSER_CONTEXT_MAX_PROMPT_TOKENS", "200000")
        monkeypatch.setenv("ELSPETH_WEB__COMPOSER_MAX_DISCOVERY_TURNS", "10")
        monkeypatch.setenv("ELSPETH_WEB__COMPOSER_TIMEOUT_SECONDS", "85.0")
        monkeypatch.setenv("ELSPETH_WEB__COMPOSER_RATE_LIMIT_PER_MINUTE", "10")
        # Phase 6A required: shareable_link_signing_key.
        #
        # DC-2 FIX-L: env-var ingestion now requires the value to be a
        # base64-encoded string (the documented ``openssl rand -base64 32``
        # recipe). The model's ``mode="before"`` validator decodes it
        # explicitly — no utf-8 multibyte ambiguity. 32 raw bytes decoded
        # is the validator floor; a 44-char base64 string satisfies it.
        import base64

        monkeypatch.setenv(
            "ELSPETH_WEB__SHAREABLE_LINK_SIGNING_KEY",
            base64.b64encode(b"\x00" * 32).decode("ascii"),
        )

    def test_parses_json_tuple_values(self, monkeypatch) -> None:
        """JSON-encoded lists are converted to tuples for tuple-typed fields."""
        monkeypatch.setenv("ELSPETH_WEB__CORS_ORIGINS", '["https://app.example.com"]')
        settings = settings_from_env()
        assert settings.cors_origins == ("https://app.example.com",)

    def test_parses_json_list_with_multiple_items(self, monkeypatch) -> None:
        monkeypatch.setenv(
            "ELSPETH_WEB__CORS_ORIGINS",
            '["https://a.example.com", "https://b.example.com"]',
        )
        settings = settings_from_env()
        assert settings.cors_origins == ("https://a.example.com", "https://b.example.com")

    def test_plain_string_passes_through(self, monkeypatch) -> None:
        monkeypatch.setenv("ELSPETH_WEB__HOST", "127.0.0.1")
        settings = settings_from_env()
        assert settings.host == "127.0.0.1"

    def test_reads_aws_ecs_deployment_fields_as_explicitly_set(self, tmp_path, monkeypatch) -> None:
        data_dir = tmp_path / "data"
        payload_store_path = tmp_path / "payloads"
        monkeypatch.setenv("ELSPETH_WEB__DEPLOYMENT_TARGET", "aws-ecs")
        monkeypatch.setenv("ELSPETH_WEB__OPERATOR_TELEMETRY", "aws-otlp")
        monkeypatch.setenv("ELSPETH_WEB__OPERATOR_TELEMETRY_ENVIRONMENT", "test")
        monkeypatch.setenv("ELSPETH_WEB__DATA_DIR", str(data_dir))
        monkeypatch.setenv("ELSPETH_WEB__PAYLOAD_STORE_PATH", str(payload_store_path))

        settings = settings_from_env()

        assert settings.deployment_target == "aws-ecs"
        assert settings.data_dir == data_dir.resolve()
        assert settings.payload_store_path == payload_store_path.resolve()
        assert {"deployment_target", "data_dir", "payload_store_path"} <= settings.model_fields_set

    def test_json_integer_parsed(self, monkeypatch) -> None:
        monkeypatch.setenv("ELSPETH_WEB__PORT", "9090")
        settings = settings_from_env()
        assert settings.port == 9090
        assert isinstance(settings.port, int)

    @pytest.mark.parametrize(("raw", "expected"), [("false", False), ("true", True)])
    def test_user_secrets_enabled_from_env(self, monkeypatch, raw: str, expected: bool) -> None:
        """The operator's lockdown switch is ELSPETH_WEB__USER_SECRETS_ENABLED=false."""
        monkeypatch.setenv("ELSPETH_WEB__USER_SECRETS_ENABLED", raw)

        assert settings_from_env().user_secrets_enabled is expected

    def test_server_secret_allowlist_from_json(self, monkeypatch) -> None:
        monkeypatch.setenv("ELSPETH_WEB__SERVER_SECRET_ALLOWLIST", '["MY_KEY"]')
        settings = settings_from_env()
        assert settings.server_secret_allowlist == ("MY_KEY",)

    def test_plugin_policy_mappings_from_json(self, monkeypatch) -> None:
        monkeypatch.setenv("ELSPETH_WEB__PLUGIN_ALLOWLIST", '["sink:database"]')
        monkeypatch.setenv("ELSPETH_WEB__PLUGIN_PREFERENCES", '{"prompt_shield": ["transform:azure_prompt_shield"]}')
        monkeypatch.setenv("ELSPETH_WEB__PLUGIN_CONTROL_MODES", '{"prompt_shield": "recommend"}')
        monkeypatch.setenv(
            "ELSPETH_WEB__LLM_PROFILES",
            '{"tutorial": {"provider": "bedrock", "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0"}}',
        )
        monkeypatch.setenv("ELSPETH_WEB__DEFAULT_LLM_PROFILE", "tutorial")

        settings = settings_from_env()

        assert settings.plugin_allowlist == ("sink:database",)
        assert tuple(settings.plugin_preferences[PluginCapability.PROMPT_SHIELD]) == ("transform:azure_prompt_shield",)
        assert settings.llm_profiles["tutorial"].provider == "bedrock"

    def test_plugin_profile_env_error_does_not_echo_private_marker(self, monkeypatch) -> None:
        marker = "PRIVATE_PROFILE_BINDING_MARKER"
        monkeypatch.setenv(
            "ELSPETH_WEB__LLM_PROFILES",
            '{"tutorial": {"provider": "openrouter", "model": "openai/gpt-5-mini", '
            f'"credential_scope": "server", "credential_ref": "{marker}", "base_url": "https://marker.invalid"}}',
        )

        with pytest.raises(RuntimeError) as exc_info:
            settings_from_env()

        assert marker not in str(exc_info.value)

    @pytest.mark.parametrize(
        ("raw_allowlist", "match"),
        [
            ('[""]', "must not be empty"),
            ('["A/B"]', "must match"),
            (f'["{"A" * 257}"]', "must be <= 256"),
        ],
    )
    def test_server_secret_allowlist_rejects_malformed_names(self, monkeypatch, raw_allowlist: str, match: str) -> None:
        monkeypatch.setenv("ELSPETH_WEB__SERVER_SECRET_ALLOWLIST", raw_allowlist)
        with pytest.raises(ValidationError, match=match):
            settings_from_env()

    def test_secret_key_numeric_string_preserved(self, monkeypatch) -> None:
        """A string field set to a numeric value must stay str, not become int."""
        monkeypatch.setenv("ELSPETH_WEB__SECRET_KEY", "12345")
        settings = settings_from_env()
        assert settings.secret_key == "12345"
        assert isinstance(settings.secret_key, str)

    def test_secret_key_bool_string_preserved(self, monkeypatch) -> None:
        """'true' must stay str, not become bool(True)."""
        monkeypatch.setenv("ELSPETH_WEB__SECRET_KEY", "true")
        settings = settings_from_env()
        assert settings.secret_key == "true"
        assert isinstance(settings.secret_key, str)

    def test_secret_key_null_rejected(self, monkeypatch) -> None:
        """'null' → None for all fields; Pydantic rejects None for non-nullable str."""
        monkeypatch.setenv("ELSPETH_WEB__SECRET_KEY", "null")
        with pytest.raises(ValidationError, match="secret_key"):
            settings_from_env()

    def test_nullable_field_null_becomes_none(self, monkeypatch) -> None:
        """'null' → None for nullable fields, enabling default fallback.

        A local-auth settings load, like every test in this class: the
        break-glass endpoint overrides are all-or-none, but that rule runs
        only on the non-local branch, so this lone override reaches the field
        parser and nothing else. What is under test is the parser mapping
        'null' to None rather than to the four-character string.
        """
        monkeypatch.setenv("ELSPETH_WEB__SSO_AUTHORIZATION_ENDPOINT", "null")
        settings = settings_from_env()
        assert settings.sso_authorization_endpoint is None

    def test_nullable_db_url_null_becomes_none(self, monkeypatch) -> None:
        """'null' → None for landscape_url, so get_landscape_url() uses the default."""
        monkeypatch.setenv("ELSPETH_WEB__LANDSCAPE_URL", "null")
        settings = settings_from_env()
        assert settings.landscape_url is None

    def test_port_string_coerced_by_pydantic(self, monkeypatch) -> None:
        """Numeric string for int field is coerced by Pydantic, not json.loads."""
        monkeypatch.setenv("ELSPETH_WEB__PORT", "9090")
        settings = settings_from_env()
        assert settings.port == 9090
        assert isinstance(settings.port, int)

    def test_unknown_env_setting_rejected_with_original_name(self, monkeypatch) -> None:
        monkeypatch.setenv("ELSPETH_WEB__COMPOSER_EXPOSE_PROVDER_ERRORS", "true")

        with pytest.raises(RuntimeError, match="ELSPETH_WEB__COMPOSER_EXPOSE_PROVDER_ERRORS"):
            settings_from_env()


class TestJsonCollectionFieldsSync:
    """Structural test: _JSON_COLLECTION_FIELDS must stay in sync with WebSettings."""

    def test_all_tuple_fields_in_allowlist(self) -> None:
        """Every tuple-typed field on WebSettings must appear in _JSON_COLLECTION_FIELDS."""
        tuple_fields = {name for name, field_info in WebSettings.model_fields.items() if get_origin(field_info.annotation) is tuple}
        missing = tuple_fields - _JSON_COLLECTION_FIELDS
        assert not missing, (
            f"Tuple-typed WebSettings fields missing from _JSON_COLLECTION_FIELDS: {missing}. "
            f"Add them so settings_from_env() JSON-decodes them from env vars."
        )

    def test_no_non_tuple_fields_in_allowlist(self) -> None:
        """_JSON_COLLECTION_FIELDS must not contain non-tuple fields."""
        tuple_fields = {name for name, field_info in WebSettings.model_fields.items() if get_origin(field_info.annotation) is tuple}
        extra = _JSON_COLLECTION_FIELDS - tuple_fields
        assert not extra, f"Non-tuple fields in _JSON_COLLECTION_FIELDS: {extra}. Scalar fields should not be JSON-decoded."


class TestPeriodicOrphanCleanup:
    """Tests for _periodic_orphan_cleanup background task."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("store_error", [OSError(5, "private archive path", "/private/archive"), OSError(116, "private archive path")])
    async def test_archive_store_that_does_not_answer_never_ends_the_task(self, monkeypatch, store_error: OSError) -> None:
        """Runs are looked at in each pass, the cleanup is tried again, and one line marks each end of the wait."""
        sessions = _RecordingSessionService()
        away = app_module._ORPHAN_CLEANUP_MAX_CONSECUTIVE_FAILURES * 2 + 1
        attempts = 0
        both_waits_over = asyncio.Event()

        async def cleanup() -> int:
            nonlocal attempts
            attempts += 1
            if attempts > 2 * (away + 1):
                both_waits_over.set()
            # Two waits, each ended by one pass that reaches the store.
            if attempts % (away + 1) != 0:
                raise store_error
            return 0

        monkeypatch.setattr(sessions, "reconcile_consumed_archives", cleanup)
        with capture_logs() as logs:
            task = asyncio.create_task(
                _periodic_orphan_cleanup(
                    sessions,
                    _RecordingExecutionService(),
                    build_sessions_telemetry(),
                    session_engine=sqlite_engine(),
                    interval_seconds=0,
                    max_age_seconds=900,
                )
            )
            waiter = asyncio.create_task(both_waits_over.wait())
            await asyncio.wait({task, waiter}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
            assert both_waits_over.is_set() and not task.done()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert len(sessions.cancel_all_orphaned_runs_calls) >= 2 * (away + 1)
        assert [entry["event"] for entry in logs] == [
            "periodic_archive_cleanup_waiting",
            "periodic_archive_cleanup_resumed",
            "periodic_archive_cleanup_waiting",
            "periodic_archive_cleanup_resumed",
            "periodic_archive_cleanup_waiting",
        ]
        assert "private" not in str(logs)

    @pytest.mark.asyncio
    async def test_archive_cleanup_refused_by_the_shared_pool_is_still_bounded(self, monkeypatch) -> None:
        """Control: a refused admission is an ``OSError`` too, but no file store was asked."""
        sessions = _RecordingSessionService()
        calls = 0

        async def refused() -> int:
            nonlocal calls
            calls += 1
            raise AsyncWorkerAdmissionTimeoutError("no worker was free")

        monkeypatch.setattr(sessions, "reconcile_consumed_archives", refused)
        with capture_logs() as logs, pytest.raises(AsyncWorkerAdmissionTimeoutError):
            await asyncio.wait_for(
                _periodic_orphan_cleanup(
                    sessions,
                    _RecordingExecutionService(),
                    build_sessions_telemetry(),
                    session_engine=sqlite_engine(),
                    interval_seconds=0,
                    max_age_seconds=900,
                ),
                timeout=5,
            )
        assert calls == app_module._ORPHAN_CLEANUP_MAX_CONSECUTIVE_FAILURES
        assert len(sessions.cancel_all_orphaned_runs_calls) == calls - 1
        assert [entry["consecutive_failures"] for entry in logs] == list(range(1, calls))
        assert {entry["event"] for entry in logs} == {"periodic_archive_cleanup_pending"}

    @pytest.mark.asyncio
    async def test_archive_startup_failure_precedes_inline_custody_and_membership(self, monkeypatch, tmp_path) -> None:
        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=False))
        reached: list[str] = []

        async def fail_archive_cleanup() -> int:
            reached.append("archive")
            raise OSError("archive mount unavailable")

        async def inline_cleanup() -> None:
            reached.append("inline")

        async def membership_start(_self) -> None:
            reached.append("membership")

        monkeypatch.setattr(app.state.session_service, "reconcile_consumed_archives", fail_archive_cleanup)
        monkeypatch.setattr(app.state.blob_service, "reconcile_inline_custody_publications", inline_cleanup)
        monkeypatch.setattr(SingleProcessWebInstanceMembership, "start", membership_start)
        with pytest.raises(OSError, match="archive mount unavailable"):
            async with lifespan(app):
                pytest.fail("startup must not serve with unresolved consumed custody")
        assert reached == ["archive"]

    @pytest.mark.asyncio
    async def test_calls_cancel_all_with_max_age(self) -> None:
        """Periodic cleanup passes max_age_seconds (not None) to cancel_all_orphaned_runs.

        Synchronisation: an ``asyncio.Event`` set by the fake
        ``cancel_all_orphaned_runs`` makes the test wait for exactly one
        loop iteration — no wall-clock sleep, no inverted-flake risk if
        the loop scheduler is slow on a loaded CI box.
        """
        called = asyncio.Event()

        async def signal_called(**_: object) -> int:
            called.set()
            return 0

        session_service = _RecordingSessionService(cancel_side_effect=signal_called)
        execution_service = _RecordingExecutionService()

        telemetry = build_sessions_telemetry()
        task = asyncio.create_task(
            _periodic_orphan_cleanup(
                session_service, execution_service, telemetry, session_engine=sqlite_engine(), interval_seconds=0, max_age_seconds=900
            )
        )
        try:
            await asyncio.wait_for(called.wait(), timeout=5.0)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        assert session_service.cancel_all_orphaned_runs_calls == [
            {
                "max_age_seconds": 900,
                "exclude_run_ids": frozenset(),
                "reason": "Orphaned by periodic cleanup — no active executor thread",
            }
        ]
        assert observed_value(telemetry.orphaned_runs_cancelled_total) == 0

    @pytest.mark.asyncio
    async def test_periodic_cleanup_emits_cancelled_count_to_telemetry(self) -> None:
        cleanup_called = asyncio.Event()

        async def signal_called(**_: object) -> int:
            cleanup_called.set()
            return 3

        session_service = _RecordingSessionService(cancel_side_effect=signal_called)
        execution_service = _RecordingExecutionService(live_run_ids=frozenset({"run-live"}))
        telemetry = build_sessions_telemetry()

        task = asyncio.create_task(
            _periodic_orphan_cleanup(
                session_service, execution_service, telemetry, session_engine=sqlite_engine(), interval_seconds=0, max_age_seconds=900
            )
        )
        try:
            await asyncio.wait_for(cleanup_called.wait(), timeout=5.0)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        assert observed_value(telemetry.orphaned_runs_cancelled_total) == 3
        counter = telemetry.orphaned_runs_cancelled_total
        assert isinstance(counter, _FakeCounter)
        amount, attrs, _context = counter.calls[0]
        assert amount == 3
        assert attrs == {"source": "periodic", "excluded_live_runs": 1}

    @pytest.mark.asyncio
    async def test_continues_after_exception(self) -> None:
        """Periodic cleanup logs recoverable audit/DB failures and keeps running.

        The catch in _periodic_orphan_cleanup retries OperationalError and
        refused shared-pool admission, up to the consecutive-failure bound.
        Other failure classes still end the task.
        A prior iteration used RuntimeError here, which is now the wrong
        signal: RuntimeError is a programmer-bug class and must propagate
        past the catch (see the companion programmer-bug test below).

        The leak assertions on the structured log entry verify that the
        exc_info drop holds: the DB URL fragment and SQL statement from
        the OperationalError __cause__ chain must NOT appear in the
        emitted event.
        """
        from structlog.testing import capture_logs

        # Function-form side_effect rather than a two-item list: a finite
        # list exhausts into StopAsyncIteration (which the narrowed catch
        # deliberately does NOT absorb). A callable cycling "fail once,
        # then succeed forever" avoids that artifact while precisely
        # modelling transient-failure-then-recovery.  An ``asyncio.Event``
        # set on the second (recovery) call gates the test on observed
        # behaviour, not a wall-clock sleep.
        call_count = {"n": 0}
        recovered = asyncio.Event()

        async def cancel_side_effect(**_: object) -> int:
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise busy_store()
            recovered.set()
            return 2

        session_service = _RecordingSessionService(cancel_side_effect=cancel_side_effect)
        execution_service = _RecordingExecutionService()

        with capture_logs() as cap_logs:
            telemetry = build_sessions_telemetry()
            task = asyncio.create_task(
                _periodic_orphan_cleanup(
                    session_service, execution_service, telemetry, session_engine=sqlite_engine(), interval_seconds=0, max_age_seconds=3600
                )
            )
            try:
                await asyncio.wait_for(recovered.wait(), timeout=5.0)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        assert len(session_service.cancel_all_orphaned_runs_calls) >= 2

        failure_events = [entry for entry in cap_logs if entry.get("event") == "periodic_orphan_cleanup_failed"]
        assert len(failure_events) >= 1, cap_logs
        event = failure_events[0]
        assert event["exc_class"] == "OperationalError"
        # exc_info-derived fields MUST NOT appear — the canonical
        # redaction pattern applies to every slog.error on a path that
        # handles SQLAlchemy __cause__ chains.
        assert "exc_info" not in event
        assert "exception" not in event
        assert "stack_info" not in event
        assert "db unavailable" not in str(event)
        assert "SELECT * FROM runs" not in str(event)

    @pytest.mark.asyncio
    async def test_schema_compatibility_failure_terminates_task_without_leaking_detail(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An incompatible Landscape schema is operator-actionable state, not
        a transient: retrying every interval can never fix it. It must escape
        the narrowed catch (terminating the task so it surfaces at lifespan
        shutdown, same mechanism as programmer bugs) and must not be logged
        through the redacted retry channel."""
        sentinel = "opaque-schema-secret SELECT raw_schema FROM forbidden"
        finalize_calls: list[bool] = []

        class _RecordSessionService:
            async def reconcile_consumed_archives(self) -> int:
                return 0

            async def cancel_all_orphaned_run_records(self, **_kwargs: object) -> list[RunRecord]:
                return []

            async def list_pending_landscape_reconciliations(self) -> list[RunRecord]:
                return []

            async def mark_landscape_reconciliation_outcomes(self, **_kwargs: object) -> None:
                return None

        def finalize(
            _url: str,
            _runs: list[RunRecord],
            *,
            create_tables: bool,
        ) -> tuple[frozenset[object], frozenset[object]]:
            finalize_calls.append(create_tables)
            raise SchemaCompatibilityError(sentinel)

        monkeypatch.setattr(app_module, "_finalize_orphaned_landscape_runs", finalize)
        telemetry = build_sessions_telemetry()
        with capture_logs() as logs:
            task = asyncio.create_task(
                _periodic_orphan_cleanup(
                    _RecordSessionService(),  # type: ignore[arg-type]
                    _RecordingExecutionService(),
                    telemetry,
                    session_engine=sqlite_engine(),
                    interval_seconds=0,
                    max_age_seconds=3600,
                    landscape_url="postgresql://runtime@db/landscape",
                    create_tables=False,
                )
            )
            with pytest.raises(SchemaCompatibilityError):
                await asyncio.wait_for(task, timeout=5.0)

        assert finalize_calls == [False]
        failures = [entry for entry in logs if entry.get("event") == "periodic_orphan_cleanup_failed"]
        assert failures == []

    @pytest.mark.asyncio
    async def test_cancellation_is_clean(self) -> None:
        """Task cancellation doesn't raise or leave dangling state."""
        session_service = _RecordingSessionService(cancel_result=0)
        execution_service = _RecordingExecutionService()

        telemetry = build_sessions_telemetry()
        task = asyncio.create_task(
            _periodic_orphan_cleanup(
                session_service, execution_service, telemetry, session_engine=sqlite_engine(), interval_seconds=10, max_age_seconds=3600
            )
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_programmer_bug_terminates_task_and_does_not_log(self) -> None:
        """Programmer-bug exceptions (AttributeError, TypeError, AssertionError)
        raised by either callee MUST escape the narrowed catch, killing the
        background task so the bug surfaces at lifespan shutdown rather than
        being silently logged every interval.

        This is the guardrail for the narrowed catch at
        _periodic_orphan_cleanup: replacing ``except Exception`` with
        ``except OperationalError`` means a drifted attribute on
        ExecutionServiceImpl, a signature change on SessionServiceImpl, or
        an assertion violation now terminates the task immediately. A future
        regression that re-widens the catch would turn production into an
        error-storm — one bug logged every interval forever — and would fail
        this test because (a) the task would not raise when awaited and (b)
        the periodic_orphan_cleanup_failed event would appear.
        """
        from structlog.testing import capture_logs

        session_service = _RecordingSessionService()
        # AttributeError from get_live_run_ids — canonical Tier-1/2 programmer
        # bug (e.g., _shutdown_events replaced with a non-mapping type).
        execution_service = _RecordingExecutionService(
            get_live_run_ids_error=AttributeError("ExecutionServiceImpl has no attribute '_shutdown_events'")
        )

        with capture_logs() as cap_logs:
            telemetry = build_sessions_telemetry()
            task = asyncio.create_task(
                _periodic_orphan_cleanup(
                    session_service, execution_service, telemetry, session_engine=sqlite_engine(), interval_seconds=0, max_age_seconds=3600
                )
            )
            # Task must terminate on its own with the AttributeError.
            # ``asyncio.wait_for`` provides the deterministic wait: if the
            # narrow-catch regresses to ``except Exception``, the task
            # stays alive and the wait_for fires TimeoutError instead of
            # AttributeError — distinguishable failure modes in the
            # pytest.raises block below.  No task.cancel() anywhere on
            # the happy path — if the bug propagates, cancel is
            # unnecessary; if it doesn't, cancel would mask the bug.
            with pytest.raises(AttributeError) as exc_info:
                await asyncio.wait_for(task, timeout=5.0)

        assert "_shutdown_events" in str(exc_info.value)

        # cancel_all_orphaned_runs must NOT have been called — the bug
        # short-circuits before the DB write.
        assert session_service.cancel_all_orphaned_runs_calls == []

        # No periodic_orphan_cleanup_failed event — the catch did not fire,
        # so the structured logging path was not reached. A regression that
        # widens the catch would cause this assertion to fail.
        failure_events = [entry for entry in cap_logs if entry.get("event") == "periodic_orphan_cleanup_failed"]
        assert failure_events == [], cap_logs

    @pytest.mark.asyncio
    async def test_excludes_live_run_ids(self) -> None:
        """Periodic cleanup passes live run IDs as exclude_run_ids."""
        cleanup_called = asyncio.Event()

        async def _cancel_all_orphaned_runs(**_kwargs):
            cleanup_called.set()
            return 0

        session_service = _RecordingSessionService(cancel_side_effect=_cancel_all_orphaned_runs)
        live_ids = frozenset({"run-1", "run-2"})
        execution_service = _RecordingExecutionService(live_run_ids=live_ids)

        telemetry = build_sessions_telemetry()
        task = asyncio.create_task(
            _periodic_orphan_cleanup(
                session_service, execution_service, telemetry, session_engine=sqlite_engine(), interval_seconds=0, max_age_seconds=3600
            )
        )
        await asyncio.wait_for(cleanup_called.wait(), timeout=5.0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        assert execution_service.get_live_run_ids_calls >= 1
        assert session_service.cancel_all_orphaned_runs_calls == [
            {
                "max_age_seconds": 3600,
                "exclude_run_ids": live_ids,
                "reason": "Orphaned by periodic cleanup — no active executor thread",
            }
        ]

    @pytest.mark.asyncio
    async def test_persistent_operational_error_escalates_after_bound(self) -> None:
        """Contention absorption is bounded: after the consecutive-failure
        bound the sweeper stops presuming transience and re-raises, so the
        stored failure surfaces through the task-death route instead of being
        logged every interval forever."""

        async def always_fail(**_: object) -> int:
            raise busy_store()

        session_service = _RecordingSessionService(cancel_side_effect=always_fail)
        execution_service = _RecordingExecutionService()

        with capture_logs() as cap_logs:
            telemetry = build_sessions_telemetry()
            task = asyncio.create_task(
                _periodic_orphan_cleanup(
                    session_service, execution_service, telemetry, session_engine=sqlite_engine(), interval_seconds=0, max_age_seconds=3600
                )
            )
            with pytest.raises(OperationalError):
                await asyncio.wait_for(task, timeout=5.0)

        bound = app_module._ORPHAN_CLEANUP_MAX_CONSECUTIVE_FAILURES
        assert len(session_service.cancel_all_orphaned_runs_calls) == bound

        failure_events = [entry for entry in cap_logs if entry.get("event") == "periodic_orphan_cleanup_failed"]
        escalation_events = [entry for entry in cap_logs if entry.get("event") == "periodic_orphan_cleanup_escalating"]
        assert len(failure_events) == bound - 1
        assert len(escalation_events) == 1
        event = escalation_events[0]
        assert event["exc_class"] == "OperationalError"
        assert event["consecutive_failures"] == bound
        # The redaction pattern holds on the escalation event too.
        assert "db unavailable" not in str(event)
        assert "SELECT * FROM runs" not in str(event)

    @pytest.mark.asyncio
    async def test_recovery_resets_the_escalation_counter(self) -> None:
        """A successful sweep resets the consecutive-failure counter: only an
        unbroken failure run escalates. Without the reset, the post-recovery
        failure below would be failure number ``bound`` and kill the task, and
        the second recovery would never be observed."""
        bound = app_module._ORPHAN_CLEANUP_MAX_CONSECUTIVE_FAILURES
        second_recovery = asyncio.Event()
        call_count = {"n": 0}

        async def fail_recover_fail_recover(**_: object) -> int:
            call_count["n"] += 1
            if call_count["n"] <= bound - 1 or call_count["n"] == bound + 1:
                raise busy_store()
            if call_count["n"] >= bound + 2:
                second_recovery.set()
            return 0

        session_service = _RecordingSessionService(cancel_side_effect=fail_recover_fail_recover)
        execution_service = _RecordingExecutionService()

        telemetry = build_sessions_telemetry()
        task = asyncio.create_task(
            _periodic_orphan_cleanup(
                session_service, execution_service, telemetry, session_engine=sqlite_engine(), interval_seconds=0, max_age_seconds=3600
            )
        )
        try:
            await asyncio.wait_for(second_recovery.wait(), timeout=5.0)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "standing_exc",
        [
            pytest.param(ProgrammingError("SELECT bad", {}, Exception("no such column")), id="programming_error"),
            pytest.param(OSError("sessions.db unreachable"), id="os_error"),
        ],
    )
    async def test_standing_faults_terminate_task_immediately(self, standing_exc: Exception) -> None:
        """Only OperationalError models transient contention. A non-operational
        SQLAlchemyError or a raw OSError is standing operator/programmer state:
        it must escape the catch on the first occurrence — no retry, no
        redacted-retry log event."""

        async def raise_standing(**_: object) -> int:
            raise standing_exc

        session_service = _RecordingSessionService(cancel_side_effect=raise_standing)
        execution_service = _RecordingExecutionService()

        with capture_logs() as cap_logs:
            telemetry = build_sessions_telemetry()
            task = asyncio.create_task(
                _periodic_orphan_cleanup(
                    session_service, execution_service, telemetry, session_engine=sqlite_engine(), interval_seconds=0, max_age_seconds=3600
                )
            )
            with pytest.raises(type(standing_exc)):
                await asyncio.wait_for(task, timeout=5.0)

        assert len(session_service.cancel_all_orphaned_runs_calls) == 1
        failure_events = [entry for entry in cap_logs if entry.get("event") == "periodic_orphan_cleanup_failed"]
        assert failure_events == [], cap_logs


class TestOrphanLandscapeReconciliation:
    """Cross-DB orphan cleanup reconciliation."""

    def test_terminalizes_landscape_run_rows_for_cancelled_session_runs(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        (settings.data_dir / "runs").mkdir(exist_ok=True)
        landscape_url = settings.get_landscape_url()
        landscape_run_id = "lscp-orphan-1"
        with LandscapeDB.from_url(landscape_url) as db:
            RecorderFactory(db).run_lifecycle.begin_run(
                config={},
                canonical_version="v1",
                run_id=landscape_run_id,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
            expire_leader_seat(db, landscape_run_id)

        cancelled_run = RunRecord(
            id=uuid4(),
            session_id=uuid4(),
            state_id=uuid4(),
            status="cancelled",
            started_at=datetime.now(tz=UTC),
            finished_at=datetime.now(tz=UTC),
            rows_processed=0,
            rows_succeeded=0,
            rows_failed=0,
            rows_routed_success=0,
            rows_routed_failure=0,
            rows_quarantined=0,
            error="Orphaned by server restart - no active process",
            landscape_run_id=landscape_run_id,
            pipeline_yaml=None,
        )

        complete, absent = app_module._finalize_orphaned_landscape_runs(landscape_url, [cancelled_run])

        assert complete == frozenset({cancelled_run.id})
        assert absent == frozenset()

        with LandscapeDB.from_url(landscape_url) as db:
            run = RecorderFactory(db).run_lifecycle.get_run(landscape_run_id)

        assert run is not None
        assert run.status == RunStatus.INTERRUPTED
        assert run.completed_at is not None

    def test_live_leader_seat_defers_reconciliation_and_leaves_the_run_running(self, tmp_path: Path) -> None:
        """ADR-048 §4: a run whose seat is still live is NOT orphaned — no write, no outcome, retried next sweep."""
        settings = _settings(tmp_path)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        (settings.data_dir / "runs").mkdir(exist_ok=True)
        landscape_url = settings.get_landscape_url()
        landscape_run_id = "lscp-live-leader"
        with LandscapeDB.from_url(landscape_url) as db:
            RecorderFactory(db).run_lifecycle.begin_run(
                config={},
                canonical_version="v1",
                run_id=landscape_run_id,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
        cancelled_run = RunRecord(
            id=uuid4(),
            session_id=uuid4(),
            state_id=uuid4(),
            status="cancelled",
            started_at=datetime.now(tz=UTC),
            finished_at=datetime.now(tz=UTC),
            rows_processed=0,
            rows_succeeded=0,
            rows_failed=0,
            rows_routed_success=0,
            rows_routed_failure=0,
            rows_quarantined=0,
            error="Orphaned by server restart - no active process",
            landscape_run_id=landscape_run_id,
            pipeline_yaml=None,
        )

        with capture_logs() as logs:
            complete, absent = app_module._finalize_orphaned_landscape_runs(landscape_url, [cancelled_run])

        assert complete == frozenset()
        assert absent == frozenset()
        assert any(entry.get("event") == "orphan_landscape_run_leader_live" for entry in logs), logs
        with LandscapeDB.from_url(landscape_url) as db:
            run = RecorderFactory(db).run_lifecycle.get_run(landscape_run_id)
        assert run is not None
        assert run.status == RunStatus.RUNNING
        assert run.completed_at is None

    @pytest.mark.parametrize("owner_status", [status for status in RunStatus if status is not RunStatus.RUNNING])
    @pytest.mark.parametrize("owner_ends", ["before_the_cleanup", "between_the_read_and_the_takeover"])
    def test_orphan_that_ends_on_its_own_keeps_its_outcome_and_completes_reconciliation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner_status: RunStatus, owner_ends: str
    ) -> None:
        """A run that ends on its own while orphan cleanup is under way keeps its own outcome.

        The control ends it before the cleanup reads the run; the interleave ends
        it after that read and before the takeover. Both leave the runs row and
        the coordination events exactly as the owner wrote them, and both report
        the Sessions run as complete: its later write swaps the pending
        reconciliation suffix for the complete one and leaves the status alone.
        """
        from elspeth.contracts.coordination import CoordinationToken
        from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
        from elspeth.core.landscape.schema import run_coordination_events_table, runs_table
        from tests.fixtures.landscape import leader_token_for

        settings = _settings(tmp_path)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        (settings.data_dir / "runs").mkdir(exist_ok=True)
        landscape_url = settings.get_landscape_url()
        landscape_run_id = "lscp-owner-ends"
        cancelled_run = RunRecord(
            id=uuid4(),
            session_id=uuid4(),
            state_id=uuid4(),
            status="cancelled",
            started_at=datetime.now(tz=UTC),
            finished_at=datetime.now(tz=UTC),
            rows_processed=0,
            rows_succeeded=0,
            rows_failed=0,
            rows_routed_success=0,
            rows_routed_failure=0,
            rows_quarantined=0,
            error="Orphaned by server restart - no active process",
            landscape_run_id=landscape_run_id,
            pipeline_yaml=None,
        )
        owner_image: dict[str, object] = {}
        with LandscapeDB.from_url(landscape_url) as db:
            repositories = RecorderFactory(db)
            repositories.run_lifecycle.begin_run(
                config={},
                canonical_version="v1",
                run_id=landscape_run_id,
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
            owner = leader_token_for(db, landscape_run_id)

            def owner_records_its_outcome() -> None:
                repositories.run_lifecycle.complete_run(owner_status, coordination_token=owner)
                repositories.run_coordination.release_seat(token=owner)
                with db.engine.connect() as conn:
                    owner_image["runs"] = conn.execute(select(runs_table)).all()
                    owner_image["events"] = conn.execute(select(run_coordination_events_table)).all()

            if owner_ends == "before_the_cleanup":
                owner_records_its_outcome()
            else:
                real_acquire = RunCoordinationRepository.acquire_run_leadership

                def owner_ends_before_the_takeover(
                    self: RunCoordinationRepository, *, run_id: str, worker_id: str, window_seconds: float, entry_point
                ) -> CoordinationToken:
                    if not owner_image:
                        owner_records_its_outcome()
                    return real_acquire(self, run_id=run_id, worker_id=worker_id, window_seconds=window_seconds, entry_point=entry_point)

                monkeypatch.setattr(RunCoordinationRepository, "acquire_run_leadership", owner_ends_before_the_takeover)

            complete, absent = app_module._finalize_orphaned_landscape_runs(landscape_url, [cancelled_run])

            assert owner_image, "the owner's completion never ran"
            assert complete == frozenset({cancelled_run.id})
            assert absent == frozenset()
            with db.engine.connect() as conn:
                assert conn.execute(select(runs_table)).all() == owner_image["runs"]
                assert conn.execute(select(run_coordination_events_table)).all() == owner_image["events"]

    def test_missing_landscape_row_returns_absent_outcome_without_identifier_log(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        (settings.data_dir / "runs").mkdir(exist_ok=True)
        landscape_url = settings.get_landscape_url()
        with LandscapeDB.from_url(landscape_url):
            pass
        cancelled_run = RunRecord(
            id=uuid4(),
            session_id=uuid4(),
            state_id=uuid4(),
            status="cancelled",
            started_at=datetime.now(tz=UTC),
            finished_at=datetime.now(tz=UTC),
            rows_processed=0,
            rows_succeeded=0,
            rows_failed=0,
            rows_routed_success=0,
            rows_routed_failure=0,
            rows_quarantined=0,
            error="orphaned",
            landscape_run_id="RAW_MISSING_ANCHOR_SENTINEL",
            pipeline_yaml=None,
        )
        with capture_logs() as logs:
            complete, absent = app_module._finalize_orphaned_landscape_runs(landscape_url, [cancelled_run])
        assert complete == frozenset()
        assert absent == frozenset({cancelled_run.id})
        assert "RAW_MISSING_ANCHOR_SENTINEL" not in repr(logs)

    def test_validate_only_reconciliation_rejects_fresh_database_without_creating_tables(self, tmp_path: Path) -> None:
        database_path = tmp_path / "fresh-landscape.db"
        landscape_url = f"sqlite:///{database_path}"
        cancelled_run = RunRecord(
            id=uuid4(),
            session_id=uuid4(),
            state_id=uuid4(),
            status="cancelled",
            started_at=datetime.now(tz=UTC),
            finished_at=datetime.now(tz=UTC),
            rows_processed=0,
            rows_succeeded=0,
            rows_failed=0,
            rows_routed_success=0,
            rows_routed_failure=0,
            rows_quarantined=0,
            error="orphaned",
            landscape_run_id="lscp-missing-schema",
            pipeline_yaml=None,
        )

        with pytest.raises(SchemaCompatibilityError):
            app_module._finalize_orphaned_landscape_runs(
                landscape_url,
                [cancelled_run],
                create_tables=False,
            )

        engine = create_engine(landscape_url)
        try:
            assert inspect(engine).get_table_names() == []
        finally:
            engine.dispose()


class TestDataDirCreation:
    """Bug 4: create_app() must create data_dir before any DB access."""

    def test_create_app_creates_nonexistent_data_dir(self, tmp_path) -> None:
        fresh_dir = tmp_path / "nonexistent" / "nested"
        settings = WebSettings(
            data_dir=fresh_dir,
            composer_max_composition_turns=15,
            composer_context_max_prompt_tokens=200_000,
            composer_max_discovery_turns=10,
            composer_timeout_seconds=85.0,
            composer_rate_limit_per_minute=10,
            shareable_link_signing_key=SecretBytes(b"\x00" * 32),
        )
        create_app(settings)
        assert fresh_dir.exists()
        assert fresh_dir.is_dir()


class TestDefaultLandscapeStartup:
    """Default web startup must gate Landscape before serving auth traffic."""

    def test_stale_landscape_fails_before_local_auth_database_mutation(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)
        landscape_path = tmp_path / "runs" / "audit.db"
        landscape_path.parent.mkdir(parents=True)

        with LandscapeDB.from_url(settings.get_landscape_url()):
            pass

        stale_epoch = SQLITE_SCHEMA_EPOCH - 1
        engine = create_engine(settings.get_landscape_url())
        with engine.begin() as conn:
            conn.exec_driver_sql(f"PRAGMA user_version = {stale_epoch}")
            conn.exec_driver_sql(
                "UPDATE elspeth_schema_identity SET schema_epoch = ? WHERE singleton_id = 1",
                (stale_epoch,),
            )
        engine.dispose()

        with pytest.raises(SchemaCompatibilityError, match="schema epoch is incompatible"):
            create_app(settings)

        assert landscape_path.exists()
        assert (tmp_path / "auth.db").exists() is False

    def test_fresh_startup_creates_current_landscape_and_auth_write_persists(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path)

        app = create_app(settings)

        engine = create_engine(settings.get_landscape_url())
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == SQLITE_SCHEMA_EPOCH
        engine.dispose()

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/auth/login",
                "headers": [],
                "client": ("127.0.0.1", 12345),
            }
        )
        request.state.request_id = "startup-gate-regression"
        app.state.auth_audit_recorder.record_login_success(
            request,
            provider="local",
            user_id="user-1",
            username="alice",
        )

        engine = create_engine(settings.get_landscape_url())
        with engine.connect() as conn:
            row = conn.exec_driver_sql("SELECT event_type, outcome, user_id, request_id FROM auth_events").one()
        engine.dispose()
        assert row == ("login", "success", "user-1", "startup-gate-regression")


class TestValidationErrorRedaction:
    """SECURITY: 422 responses must never echo sensitive request body values.

    The global RequestValidationError handler registered in create_app()
    allowlists only {type, loc, msg} — stripping ``input``, ``ctx``, and
    ``url`` to prevent credential leakage on any route.

    These tests exercise the *real* handler wired by create_app(), unlike the
    unit tests in test_routes.py which register a local duplicate.
    """

    _SAFE_KEYS = frozenset({"type", "loc", "msg"})

    @staticmethod
    def _authed_client(tmp_path: Path) -> TestClient:
        """Build a TestClient against create_app() with auth bypassed."""
        from elspeth.web.auth.middleware import get_current_user
        from elspeth.web.auth.models import UserIdentity

        app = create_app(_settings(tmp_path))
        with app.state.session_engine.begin() as conn:
            _ensure_test_user(conn, identity_id="test-user")

        identity = UserIdentity(user_id="test-user", username="test-user")

        async def _mock_user() -> UserIdentity:
            return identity

        app.dependency_overrides[get_current_user] = _mock_user
        return TestClient(app, raise_server_exceptions=False)

    def test_secrets_route_redacts_input(self, tmp_path) -> None:
        """POST /api/secrets with wrong value type must not echo the value."""
        client = self._authed_client(tmp_path)
        request_id = "trace-validation-422"
        secret_canary = "super-secret-hunter2"
        with capture_logs() as logs:
            resp = client.post(
                "/api/secrets",
                headers={"X-Request-ID": request_id},
                json={"name": "API_KEY", "value": {"nested": secret_canary}},
            )
        assert resp.status_code == 422
        body = resp.json()
        body_text = resp.text
        assert secret_canary not in body_text
        assert secret_canary not in repr(logs)
        assert body["request_id"] == request_id
        assert resp.headers["X-Request-ID"] == request_id
        assert logs == [
            {
                "event": "http_validation_error_envelope",
                "log_level": "warning",
                "request_id": request_id,
                "status_code": 422,
            }
        ]
        for error in body["detail"]:
            assert set(error.keys()) <= self._SAFE_KEYS

    def test_unknown_credential_shaped_request_key_is_redacted_from_location(self, tmp_path) -> None:
        from elspeth.web.auth.models import UserIdentity

        client = self._authed_client(tmp_path)
        candidate = "ghp_" + "a" * 36
        identity = UserIdentity(user_id="test-user", username="test-user")

        with (
            patch("elspeth.web.auth.admin_routes.get_current_user", autospec=True, return_value=identity),
            patch("elspeth.web.auth.admin_routes.can_manage_local_accounts", autospec=True, return_value=True),
        ):
            resp = client.request(
                "DELETE",
                "/api/auth/admin/users/another-user",
                json={"reason": "ordinary", candidate: "ordinary"},
            )

        assert resp.status_code == 422
        assert candidate not in resp.text
        assert "<redacted-secret>" in resp.text

    def test_malformed_url_without_credential_material_is_not_a_credential_refusal(self, tmp_path) -> None:
        # Admission treats text the URL parser rejects as text: with no userinfo
        # or credential parameter in it, it is not credential material.
        from elspeth.web.auth.models import UserIdentity

        client = self._authed_client(tmp_path)
        identity = UserIdentity(user_id="test-user", username="test-user")

        with (
            patch("elspeth.web.auth.admin_routes.get_current_user", autospec=True, return_value=identity),
            patch("elspeth.web.auth.admin_routes.can_manage_local_accounts", autospec=True, return_value=True),
        ):
            resp = client.request(
                "DELETE",
                "/api/auth/admin/users/another-user",
                headers={"X-Request-ID": "malformed-url-admitted"},
                json={"reason": "http://["},
            )

        assert resp.status_code != 422, resp.text
        assert "credential_material_rejected" not in resp.text

    def test_malformed_url_with_userinfo_in_request_is_a_fixed_value_free_refusal(self, tmp_path) -> None:
        from elspeth.web.auth.models import UserIdentity

        client = self._authed_client(tmp_path)
        # The URL parser rejects the bracket; the raw-text userinfo check still finds the credential.
        candidate = "http://[operator:" + "hunter2" + "@db.example"
        identity = UserIdentity(user_id="test-user", username="test-user")

        with (
            patch("elspeth.web.auth.admin_routes.get_current_user", autospec=True, return_value=identity),
            patch("elspeth.web.auth.admin_routes.can_manage_local_accounts", autospec=True, return_value=True),
            capture_logs() as logs,
        ):
            resp = client.request(
                "DELETE",
                "/api/auth/admin/users/another-user",
                headers={"X-Request-ID": "malformed-url-refusal"},
                json={"reason": candidate},
            )

        assert resp.status_code == 422
        assert candidate not in resp.text
        assert candidate not in repr(logs)
        assert "credential" in resp.text

    def test_validation_response_survives_a_warning_sink_failure(self, tmp_path: Path) -> None:
        """Operational correlation logging cannot replace the primary 422."""
        with patch("elspeth.web.app.structlog.get_logger") as get_logger:
            get_logger.return_value.warning.side_effect = RuntimeError("logging backend unavailable")
            app = create_app(_settings(tmp_path))

        from elspeth.web.auth.middleware import get_current_user
        from elspeth.web.auth.models import UserIdentity

        with app.state.session_engine.begin() as conn:
            _ensure_test_user(conn, identity_id="test-user")

        async def _mock_user() -> UserIdentity:
            return UserIdentity(user_id="test-user", username="test-user")

        app.dependency_overrides[get_current_user] = _mock_user
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/api/secrets",
            headers={"X-Request-ID": "trace-validation-log-failure"},
            json={"name": "API_KEY", "value": {"bad": "type"}},
        )

        assert resp.status_code == 422
        assert resp.json()["request_id"] == "trace-validation-log-failure"
        get_logger.return_value.warning.assert_called_once_with(
            "http_validation_error_envelope",
            status_code=422,
            request_id="trace-validation-log-failure",
        )

    @pytest.mark.asyncio
    async def test_validation_tier_one_warning_failure_escapes(self, tmp_path: Path) -> None:
        """Registered Tier-1 failures outrank even the primary validation response."""
        with patch("elspeth.web.app.structlog.get_logger") as get_logger:
            get_logger.return_value.warning.side_effect = FrameworkBugError("logger invariant failed")
            app = create_app(_settings(tmp_path))

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/secrets",
                "headers": [],
                "query_string": b"",
            }
        )
        request.state.request_id = "trace-validation-tier-one"
        validation_error = RequestValidationError(
            [
                {
                    "type": "string_type",
                    "loc": ("body", "value"),
                    "msg": "Input should be a valid string",
                    "input": {"sensitive": "canary"},
                }
            ]
        )
        handler = app.exception_handlers[RequestValidationError]

        with pytest.raises(FrameworkBugError, match="logger invariant failed"):
            await handler(request, validation_error)

    def test_redaction_preserves_error_structure(self, tmp_path) -> None:
        """Redacted errors retain type, loc, msg for client debugging."""
        client = self._authed_client(tmp_path)
        resp = client.post(
            "/api/secrets",
            json={"name": "API_KEY", "value": {"bad": "type"}},
        )
        assert resp.status_code == 422
        errors = resp.json()["detail"]
        assert len(errors) > 0
        for error in errors:
            assert "type" in error
            assert "loc" in error
            assert "msg" in error

    def test_redaction_strips_input_ctx_url_keys(self, tmp_path) -> None:
        """Forbidden keys (input, ctx, url) must never appear in 422 detail."""
        client = self._authed_client(tmp_path)
        resp = client.post(
            "/api/secrets",
            json={"name": "API_KEY", "value": 12345},
        )
        assert resp.status_code == 422
        _FORBIDDEN_KEYS = {"input", "ctx", "url"}
        for error in resp.json()["detail"]:
            assert not _FORBIDDEN_KEYS & set(error.keys()), f"Forbidden keys leaked in 422 response: {_FORBIDDEN_KEYS & set(error.keys())}"

    def test_sessions_message_route_redacts_input(self, tmp_path) -> None:
        """POST to a session message route with invalid body must not echo content."""
        client = self._authed_client(tmp_path)
        created = client.post("/api/sessions", json={"title": "Validation redaction"})
        assert created.status_code == 201
        session_id = created.json()["id"]
        # Send a message with state_id as a non-UUID string — triggers 422
        resp = client.post(
            f"/api/sessions/{session_id}/messages",
            json={"content": "leaked-password-value", "state_id": "not-a-uuid", "operation_id": str(uuid4())},
        )
        assert resp.status_code == 422
        body_text = resp.text
        assert "leaked-password-value" not in body_text
        for error in resp.json()["detail"]:
            assert set(error.keys()) <= self._SAFE_KEYS


class TestSecretsExceptionHandlers:
    """Trust-boundary translation: store-layer typed errors → HTTP status codes.

    Exercises the app-level handlers for:

    * ``FingerprintKeyMissingError`` → 503 (deployment misconfigured)
    * ``SecretDecryptionError``     → 409 (re-save required)
    * ``OperationalError``           → 503 (database unavailable)
    * ``OSError``                    → 503 (SQLite / filesystem level)

    Redaction invariants (from the canonical SQLAlchemy-redaction pattern):
      - response body never contains ``str(exc)`` or ``__cause__`` fragments
      - slog event omits ``exc_info`` / ``exception`` fields
      - DB URLs, SQL text, bound parameters absent from both
    """

    @staticmethod
    def _authed_client(tmp_path: Path) -> TestClient:
        from elspeth.web.auth.middleware import get_current_user
        from elspeth.web.auth.models import UserIdentity

        app = create_app(_settings(tmp_path))
        with app.state.session_engine.begin() as conn:
            _ensure_test_user(conn, identity_id="test-user")
        identity = UserIdentity(user_id="test-user", username="test-user")

        async def _mock_user() -> UserIdentity:
            return identity

        app.dependency_overrides[get_current_user] = _mock_user
        return TestClient(app, raise_server_exceptions=False)

    # -- FingerprintKeyMissingError → 503 -------------------------------------

    def test_fingerprint_missing_on_create_returns_503(self, tmp_path, monkeypatch) -> None:
        """POST /api/secrets with ELSPETH_FINGERPRINT_KEY unset → 503.

        The eager-fingerprint design in ``UserSecretStore.set_secret``
        raises ``FingerprintKeyMissingError`` before any DB write; the
        app-level handler maps it to 503 with a deployment-guidance
        body and a correlation ``request_id``.
        """
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        client = self._authed_client(tmp_path)
        resp = client.post("/api/secrets", json={"name": "API_KEY", "value": "v"})

        assert resp.status_code == 503
        body = resp.json()
        assert body["error_type"] == "fingerprint_key_missing"
        assert "ELSPETH_FINGERPRINT_KEY" in body["detail"]
        # Correlation id must be present and echoed on the response header.
        assert body["request_id"]
        assert resp.headers["X-Request-ID"] == body["request_id"]

    def test_validate_secret_rejects_invalid_path_name_before_service_access(self, tmp_path, monkeypatch) -> None:
        """Invalid path names must fail at the HTTP boundary without probing stores."""
        client = self._authed_client(tmp_path)

        def fail_if_called(*_args: object, **_kwargs: object) -> bool:
            raise AssertionError("secret service must not be called for invalid path names")

        monkeypatch.setattr(client.app.state.secret_service, "check_user_ref_resolvable", fail_if_called)

        resp = client.post("/api/secrets/1bad/validate")

        assert resp.status_code == 422
        assert "1bad" not in resp.text

    def test_delete_secret_rejects_oversized_path_name_before_service_access(self, tmp_path, monkeypatch) -> None:
        """Oversized path names must fail closed without echoing the attacker-controlled name."""
        client = self._authed_client(tmp_path)
        oversized_name = "A" * 300

        def fail_if_called(*_args: object, **_kwargs: object) -> bool:
            raise AssertionError("secret service must not be called for invalid path names")

        monkeypatch.setattr(client.app.state.secret_service, "delete_user_secret", fail_if_called)

        resp = client.delete(f"/api/secrets/{oversized_name}")

        assert resp.status_code == 422
        assert oversized_name not in resp.text

    # -- SecretDecryptionError → 409 ------------------------------------------

    def test_decryption_failure_on_validate_returns_409(self, tmp_path, monkeypatch) -> None:
        """Validate against a secret whose master key was rotated → 409.

        Seeds a row with master_key A, then monkeypatches the store's
        master key to B so the next decrypt fails with InvalidToken —
        which the store translates to ``SecretDecryptionError`` and the
        app handler maps to 409 with re-save guidance.
        """
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fp-k")
        client = self._authed_client(tmp_path)

        # Write one secret under the original master key.
        create = client.post("/api/secrets", json={"name": "ROTATED", "value": "v"})
        assert create.status_code == 201

        # Rotate the in-memory master key on the running store — emulates
        # a deploy-time secret_key rotation without the old secrets
        # being re-saved.
        app = client.app
        user_store = app.state.secret_service._user_store
        user_store._master_key = "rotated-master-key"

        resp = client.post("/api/secrets/ROTATED/validate")

        assert resp.status_code == 409
        body = resp.json()
        assert body["error_type"] == "secret_decryption_failed"
        assert "re-save" in body["detail"].lower()
        assert body["request_id"]

    # -- OperationalError → 503 -----------------------------------------------

    def test_sqlalchemy_error_on_list_returns_503(self, tmp_path, monkeypatch) -> None:
        """Underlying ``OperationalError`` on list must surface as 503 with a redacted body.

        Redaction invariant: the response body MUST NOT contain ``str(exc)``,
        the SQL statement, or bound parameters (which can carry secrets or
        DB URLs via ``OperationalError.__cause__``).
        """
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fp-k")
        client = self._authed_client(tmp_path)

        def _raise_operational(*args, **kwargs):
            raise OperationalError(
                "SELECT * FROM user_secrets WHERE name = ?",
                {"name": "LEAK_ME"},
                Exception("postgresql://admin:sekretpass@db.internal/prod"),  # secret-scan: allow-this-line
            )

        app = client.app
        monkeypatch.setattr(app.state.secret_service, "list_refs", _raise_operational)

        resp = client.get("/api/secrets")
        assert resp.status_code == 503
        body = resp.json()
        body_text = resp.text
        assert body["error_type"] == "database_unavailable"
        assert body["request_id"]

        # Redaction invariant: no DB URL, SQL fragment, or bound param leaks.
        assert "postgresql://" not in body_text
        assert "sekretpass" not in body_text
        assert "SELECT * FROM" not in body_text
        assert "LEAK_ME" not in body_text

    def test_compile_error_is_not_laundered_to_database_unavailable(self, tmp_path, monkeypatch) -> None:
        """Programmer/configuration SQLAlchemy bugs must not be translated to retryable 503s."""
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fp-k")
        client = self._authed_client(tmp_path)

        def _raise_compile_error(*args, **kwargs):
            raise CompileError("broken query shape")

        app = client.app
        monkeypatch.setattr(app.state.secret_service, "list_refs", _raise_compile_error)

        resp = client.get("/api/secrets")
        assert resp.status_code == 500
        assert "database_unavailable" not in resp.text

    @pytest.mark.parametrize("sqlstate", ["53300", "40P01", "08006", "SECRET_SQLSTATE", "40p01", 53300, None])
    def test_database_failure_logs_only_safe_driver_and_pool_diagnostics(self, tmp_path, monkeypatch, sqlstate) -> None:
        from sqlalchemy.pool import QueuePool

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fp-k")
        client = self._authed_client(tmp_path)

        class DriverFailure(Exception):
            def __init__(self, code: object) -> None:
                super().__init__("SECRET_DRIVER_MESSAGE")
                self.sqlstate = code

        failure = DriverFailure(sqlstate)

        def fail(*args, **kwargs):
            raise OperationalError("SECRET_SQL", {"value": "SECRET_PARAM"}, failure, connection_invalidated=True)

        monkeypatch.setattr(client.app.state.secret_service, "list_refs", fail)
        pool = client.app.state.session_engine.pool
        assert isinstance(pool, QueuePool)
        with client.app.state.session_engine.connect(), capture_logs() as logs:
            expected_checked_out = pool.checkedout()
            response = client.get("/api/secrets")
        assert response.status_code == 503
        event = next(item for item in logs if item["event"] == "http_database_unavailable")
        assert event["db_sqlstate"] == (sqlstate if sqlstate in ("53300", "40P01", "08006") else None)
        assert event["db_driver_error_class"] == "DriverFailure"
        assert event["db_connection_invalidated"] is True
        assert event["session_pool_size"] == pool.size()
        assert event["session_pool_checked_out"] == expected_checked_out
        assert event["session_pool_overflow"] == pool.overflow()
        assert "SECRET_" not in str(event)
        assert "SECRET_" not in response.text

    def test_database_diagnostics_reject_driver_class_text_and_support_nonqueue_pool(self, tmp_path, monkeypatch) -> None:
        from sqlalchemy.pool import NullPool

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fp-k")
        client = self._authed_client(tmp_path)

        class DriverFailure(Exception):
            pgcode = "53300"

        DriverFailure.__name__ = "SECRET_CLASS\nforged event"

        def fail(*args, **kwargs):
            monkeypatch.setattr(client.app.state.session_engine, "pool", NullPool(unexpected_checkout))
            raise OperationalError("SECRET_SQL", {}, DriverFailure("SECRET_MESSAGE"))

        def unexpected_checkout():
            pytest.fail("diagnostics must never open a database connection")

        monkeypatch.setattr(client.app.state.secret_service, "list_refs", fail)
        with capture_logs() as logs:
            response = client.get("/api/secrets")
        assert response.status_code == 503
        event = next(item for item in logs if item["event"] == "http_database_unavailable")
        assert event["db_sqlstate"] == "53300"
        assert event["db_driver_error_class"] is None
        assert event["db_connection_invalidated"] is False
        assert event["session_pool_size"] is None
        assert event["session_pool_checked_out"] is None
        assert event["session_pool_overflow"] is None
        assert "SECRET_" not in str(event)

    # -- OSError → 503 --------------------------------------------------------

    def test_oserror_on_list_returns_503(self, tmp_path, monkeypatch) -> None:
        """A bare OSError (e.g., SQLite disk-full) must also map to 503.

        SQLite can raise OSError before SQLAlchemy wraps it; the handler
        must cover that escape path too.
        """
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fp-k")
        client = self._authed_client(tmp_path)

        def _raise_oserror(*args, **kwargs):
            raise OSError(28, "No space left on device", "/var/lib/elspeth.db")

        app = client.app
        monkeypatch.setattr(app.state.secret_service, "list_refs", _raise_oserror)

        resp = client.get("/api/secrets")
        assert resp.status_code == 503
        body = resp.json()
        assert body["error_type"] == "storage_unavailable"
        assert body["request_id"]
        # Redaction: the underlying DB file path must not leak.
        assert "/var/lib/elspeth.db" not in resp.text

    def test_filenotfound_error_is_not_laundered_to_storage_unavailable(self, tmp_path, monkeypatch) -> None:
        """Missing-path bugs must not become retryable storage-outage responses."""
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fp-k")
        client = self._authed_client(tmp_path)

        def _raise_missing_path(*args, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", "/tmp/should-have-existed")

        app = client.app
        monkeypatch.setattr(app.state.secret_service, "list_refs", _raise_missing_path)

        resp = client.get("/api/secrets")
        assert resp.status_code == 500
        assert "storage_unavailable" not in resp.text

    # -- Hypothesis property: TOCTOU-free create ------------------------------

    def test_create_ack_omits_available_and_validate_true_agrees(self, tmp_path, monkeypatch) -> None:
        """Property: create omits availability and immediate validate agrees.

        Post-eager-fingerprint, a 201 create response no longer carries a
        redundant constant ``available`` field. The honest availability
        check is the immediate validate call of the same name (with no
        intervening DELETE), which must return ``available=True``.
        """
        try:
            from hypothesis import given
            from hypothesis import strategies as st
        except ImportError:
            pytest.skip("hypothesis not installed")

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "fp-k")
        client = self._authed_client(tmp_path)

        # Names match the schema regex: ^[A-Za-z][A-Za-z0-9_]*$
        name_strategy = st.from_regex(r"^[A-Za-z][A-Za-z0-9_]{0,40}$", fullmatch=True)
        # Value must have at least one visible character; keep to printable
        # ASCII for the body to survive JSON encoding unambiguously.
        value_strategy = st.text(
            alphabet=st.characters(
                min_codepoint=0x21,
                max_codepoint=0x7E,
                blacklist_categories=(),
            ),
            min_size=1,
            max_size=40,
        )

        @given(name=name_strategy, value=value_strategy)
        def _prop(name: str, value: str) -> None:
            create = client.post("/api/secrets", json={"name": name, "value": value})
            assert create.status_code == 201, create.text
            assert "available" not in create.json()
            validate = client.post(f"/api/secrets/{name}/validate")
            assert validate.status_code == 200
            assert validate.json()["available"] is True

        _prop()


class TestDeploymentStateModeStartup:
    """Application startup policy is selected by resolved state mode."""

    def test_session_engine_reports_database_url_category(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from elspeth.contracts.database_url import parse_database_url

        def reject(*_args: object, **_kwargs: object) -> None:
            parse_database_url("postgresql://RoleK9:AppNeedleK9@HostK9:AppNeedleK9/StoreK9")  # secret-scan: allow-this-line

        monkeypatch.setattr(app_module, "create_session_engine", reject)
        with pytest.raises(ExternalStateSchemaNotReadyError) as caught:
            create_app(_external_settings(tmp_path, "default"))
        assert "session_schema" in str(caught.value)
        assert "bad_port" in str(caught.value)
        for fragment in ("postgresql", "RoleK9", "AppNeedleK9", "HostK9", "StoreK9"):
            assert fragment not in str(caught.value)

    @pytest.mark.parametrize(
        "settings",
        [
            pytest.param(
                lambda root: _settings(
                    root,
                    deployment_target="aws-ecs",
                    deployment_state_mode="sqlite-single",
                    session_db_url="sqlite:///sessions.db",
                    landscape_url="sqlite:///landscape.db",
                ),
                id="aws-rejects-sqlite",
            ),
            pytest.param(
                lambda root: _settings(
                    root,
                    deployment_target="default",
                    deployment_state_mode="external-postgresql",
                    session_db_url="sqlite:///sessions.db",
                    landscape_url="sqlite:///landscape.db",
                ),
                id="external-mode-rejects-sqlite-urls",
            ),
        ],
    )
    def test_invalid_mode_combination_precedes_all_startup_effects(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        settings: Callable[[Path], WebSettings],
    ) -> None:
        runtime = settings(tmp_path / "must-not-exist")
        side_effects: list[str] = []

        monkeypatch.setattr(
            app_module,
            "bootstrap_operator_telemetry",
            lambda *_args: side_effects.append("telemetry") or pytest.fail("telemetry bootstrapped before state resolution"),
        )
        monkeypatch.setattr(
            app_module,
            "create_session_engine",
            lambda *_args, **_kwargs: side_effects.append("engine") or pytest.fail("database URL opened before state resolution"),
        )
        monkeypatch.setattr(
            app_module.AuthAuditRecorder,
            "from_settings",
            lambda *_args: side_effects.append("auth") or pytest.fail("auth audit constructed before state resolution"),
        )
        monkeypatch.setattr(
            Path,
            "mkdir",
            lambda *_args, **_kwargs: side_effects.append("mkdir") or pytest.fail("directory created before state resolution"),
        )

        with pytest.raises(DeploymentConfigurationError):
            create_app(runtime)

        assert side_effects == []
        assert runtime.data_dir.exists() is False

    @pytest.mark.parametrize(
        "deployment_target",
        ["default", "docker-compose", "linux-systemd", "aws-ecs", "azure-container-apps", "kubernetes"],
    )
    def test_create_app_resolves_external_state_mode_exactly_once(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        deployment_target: str,
    ) -> None:
        settings = _external_settings(tmp_path / deployment_target, deployment_target)
        engine = create_engine("sqlite:///:memory:")
        real_resolve = deployment_contract_module.resolve_deployment_state_mode
        resolve_calls = 0

        def resolve(passed_settings: WebSettings) -> str:
            nonlocal resolve_calls
            resolve_calls += 1
            return real_resolve(passed_settings)

        monkeypatch.setattr(app_module, "resolve_deployment_state_mode", resolve)
        monkeypatch.setattr(deployment_contract_module, "resolve_deployment_state_mode", resolve)
        monkeypatch.setattr(app_module, "create_session_engine", lambda *_args, **_kwargs: engine)
        monkeypatch.setattr(external_state_startup_module, "validate_only_schema_or_raise", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(aws_ecs_startup_module, "validate_only_schema_or_raise", lambda *_args, **_kwargs: None)

        app = create_app(settings)

        assert resolve_calls == 1
        app.state._session_engine_finalizer()

    @pytest.mark.parametrize(
        "deployment_target",
        ["default", "docker-compose", "linux-systemd", "aws-ecs", "azure-container-apps", "kubernetes"],
    )
    def test_external_mode_uses_raw_urls_validate_only_and_one_session_engine(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        deployment_target: str,
    ) -> None:
        settings = _external_settings(tmp_path / deployment_target, deployment_target)
        engine = create_engine("sqlite:///:memory:")
        engine_calls: list[tuple[str, dict[str, object]]] = []
        schema_calls: list[tuple[WebSettings, Engine]] = []
        mkdir_calls: list[Path] = []
        original_mkdir = Path.mkdir

        def build_engine(url: str, **kwargs: object) -> Engine:
            engine_calls.append((url, kwargs))
            return engine

        def validate(passed_settings: WebSettings, passed_engine: Engine) -> None:
            schema_calls.append((passed_settings, passed_engine))

        def mkdir(path: Path, *args: object, **kwargs: object) -> None:
            mkdir_calls.append(path)
            original_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(app_module, "create_session_engine", build_engine)
        monkeypatch.setattr(external_state_startup_module, "validate_only_schema_or_raise", validate)
        monkeypatch.setattr(aws_ecs_startup_module, "validate_only_schema_or_raise", validate)
        monkeypatch.setattr(app_module, "initialize_session_schema", lambda *_args: pytest.fail("external startup ran session DDL"))
        monkeypatch.setattr(app_module, "open_landscape_db", lambda *_args: pytest.fail("external startup ran Landscape DDL"))
        monkeypatch.setattr(Path, "mkdir", mkdir)

        app = create_app(settings)

        assert app.state.deployment_state_mode == "external-postgresql"
        assert engine_calls == [
            (
                settings.session_db_url,
                {"connect_args": {"connect_timeout": 10}, "pool_size": 5, "max_overflow": 5, "pool_pre_ping": True},
            )
        ]
        assert schema_calls == [(settings, engine)]
        assert settings.data_dir not in mkdir_calls
        assert settings.data_dir / "runs" not in mkdir_calls
        app.state._session_engine_finalizer()

    @pytest.mark.parametrize(
        "deployment_target",
        ["default", "docker-compose", "linux-systemd", "azure-container-apps", "kubernetes"],
    )
    @pytest.mark.parametrize("state", ["MISSING", "STALE"])
    def test_external_noncurrent_schema_fails_without_ddl_and_disposes_session_engine(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        deployment_target: str,
        state: str,
    ) -> None:
        settings = _external_settings(tmp_path / deployment_target, deployment_target)
        engine = create_engine("sqlite:///:memory:")
        original_dispose = engine.dispose
        dispose_calls = 0

        def dispose(*args: object, **kwargs: object) -> None:
            nonlocal dispose_calls
            dispose_calls += 1
            original_dispose(*args, **kwargs)

        def reject(*_args: object, **_kwargs: object) -> None:
            raise ExternalStateSchemaNotReadyError(
                f"External-state session_schema is {state.lower()}; Run 'elspeth doctor deployment' for full diagnostics.",
                label="session_schema",
            )

        monkeypatch.setattr(engine, "dispose", dispose)
        monkeypatch.setattr(app_module, "create_session_engine", lambda *_args, **_kwargs: engine)
        monkeypatch.setattr(external_state_startup_module, "validate_only_schema_or_raise", reject)
        monkeypatch.setattr(app_module, "initialize_session_schema", lambda *_args: pytest.fail("external startup ran session DDL"))
        monkeypatch.setattr(app_module, "open_landscape_db", lambda *_args: pytest.fail("external startup ran Landscape DDL"))

        with pytest.raises(ExternalStateSchemaNotReadyError, match="doctor deployment"):
            create_app(settings)

        assert dispose_calls == 1

    def test_external_schema_failure_survives_dispose_failure_with_redacted_log(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = _external_settings(tmp_path, "linux-systemd")
        engine = create_engine("sqlite:///:memory:")
        primary = ExternalStateSchemaNotReadyError("primary schema validation failure", label="session_schema")
        cleanup_sentinel = "dispose-cleanup-sensitive-detail"
        cleanup_detail = f"{cleanup_sentinel}: {settings.session_db_url}"
        cleanup_error = RuntimeError(cleanup_detail)
        dispose_calls = 0

        def dispose(*_args: object, **_kwargs: object) -> None:
            nonlocal dispose_calls
            dispose_calls += 1
            raise cleanup_error

        def reject(*_args: object, **_kwargs: object) -> None:
            raise primary

        monkeypatch.setattr(engine, "dispose", dispose)
        monkeypatch.setattr(app_module, "create_session_engine", lambda *_args, **_kwargs: engine)
        monkeypatch.setattr(external_state_startup_module, "validate_only_schema_or_raise", reject)

        with capture_logs() as logs, pytest.raises(BaseExceptionGroup) as exc_info:
            create_app(settings)

        assert len(exc_info.value.exceptions) == 2
        assert exc_info.value.exceptions[0] is primary
        assert type(exc_info.value.exceptions[0]) is ExternalStateSchemaNotReadyError
        assert exc_info.value.exceptions[1] is cleanup_error
        assert dispose_calls == 1
        # Retained exception objects are diagnostic evidence; logging must
        # remain free of their sensitive messages and database URLs.
        assert cleanup_sentinel not in repr(logs)
        assert settings.session_db_url not in repr(logs)

    @pytest.mark.parametrize("failure", [RuntimeError("late failure"), KeyboardInterrupt()])
    def test_later_create_app_base_exception_invokes_same_one_shot_finalizer(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        failure: BaseException,
    ) -> None:
        settings = _external_settings(tmp_path, "linux-systemd")
        engine = create_engine("sqlite:///:memory:")
        original_dispose = engine.dispose
        dispose_calls = 0

        def dispose(*args: object, **kwargs: object) -> None:
            nonlocal dispose_calls
            dispose_calls += 1
            original_dispose(*args, **kwargs)

        def fail_catalog() -> object:
            raise failure

        monkeypatch.setattr(engine, "dispose", dispose)
        monkeypatch.setattr(app_module, "create_session_engine", lambda *_args, **_kwargs: engine)
        monkeypatch.setattr(external_state_startup_module, "validate_only_schema_or_raise", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(app_module, "create_catalog_service", fail_catalog)

        with pytest.raises(type(failure)):
            create_app(settings)

        assert dispose_calls == 1

    def test_later_create_app_base_exception_survives_dispose_failure_with_redacted_log(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = _external_settings(tmp_path, "linux-systemd")
        engine = create_engine("sqlite:///:memory:")
        primary = KeyboardInterrupt("primary synchronous startup failure")
        cleanup_sentinel = "dispose-cleanup-sensitive-detail"
        cleanup_detail = f"{cleanup_sentinel}: {settings.session_db_url}"
        cleanup_error = RuntimeError(cleanup_detail)
        dispose_calls = 0

        def dispose(*_args: object, **_kwargs: object) -> None:
            nonlocal dispose_calls
            dispose_calls += 1
            raise cleanup_error

        def fail_catalog() -> object:
            raise primary

        monkeypatch.setattr(engine, "dispose", dispose)
        monkeypatch.setattr(app_module, "create_session_engine", lambda *_args, **_kwargs: engine)
        monkeypatch.setattr(external_state_startup_module, "validate_only_schema_or_raise", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(app_module, "create_catalog_service", fail_catalog)

        with capture_logs() as logs, pytest.raises(BaseExceptionGroup) as exc_info:
            create_app(settings)

        assert len(exc_info.value.exceptions) == 2
        assert exc_info.value.exceptions[0] is primary
        assert type(exc_info.value.exceptions[0]) is KeyboardInterrupt
        assert exc_info.value.exceptions[1] is cleanup_error
        assert dispose_calls == 1
        # Retained exception objects are diagnostic evidence; logging must
        # remain free of their sensitive messages and database URLs.
        assert cleanup_sentinel not in repr(logs)
        assert settings.session_db_url not in repr(logs)

    @pytest.mark.asyncio
    async def test_successful_external_lifespan_finalizes_engine_exactly_once(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = _external_settings(tmp_path, "azure-container-apps", composer_boot_probe_enabled=False)
        from elspeth.web.coordination.upkeep_engine import create_lease_upkeep_engine as real_create_lease_upkeep_engine
        from elspeth.web.sessions.engine import create_session_engine as real_create_session_engine
        from elspeth.web.sessions.schema import initialize_session_schema as real_initialize_session_schema

        # External mode assumes an externally managed schema that exists
        # before boot, and the startup orphan sweep fails startup when it
        # cannot read the runs table — so the fake engine must carry the
        # real schema, not an empty in-memory database.
        engine = real_create_session_engine(f"sqlite:///{tmp_path / 'external-sessions.db'}")
        real_initialize_session_schema(engine)
        original_dispose = engine.dispose
        dispose_calls = 0

        def dispose(*args: object, **kwargs: object) -> None:
            nonlocal dispose_calls
            dispose_calls += 1
            original_dispose(*args, **kwargs)

        monkeypatch.setattr(engine, "dispose", dispose)
        monkeypatch.setattr(app_module, "create_session_engine", lambda *_args, **_kwargs: engine)
        # The upkeep pool joins the same stand-in; the PostgreSQL-only connect
        # timeout does not apply to it, but the external branch must pass the
        # main engine's timeout through.
        upkeep_connect_timeouts: list[int | None] = []

        def create_upkeep_stand_in(url: str, *, connect_timeout_seconds: int | None = None) -> Engine | None:
            upkeep_connect_timeouts.append(connect_timeout_seconds)
            return real_create_lease_upkeep_engine(url)

        monkeypatch.setattr(app_module, "create_lease_upkeep_engine", create_upkeep_stand_in)
        monkeypatch.setattr(external_state_startup_module, "validate_only_schema_or_raise", lambda *_args, **_kwargs: None)
        app = create_app(settings)
        assert upkeep_connect_timeouts == [external_state_startup_module._CONNECT_TIMEOUT_SECONDS]

        # The audit engine now starts before services. Model the externally
        # provisioned Landscape alongside the provisioned Sessions stand-in;
        # the recorder still validates it with create_tables=False.
        audit_url = f"sqlite:///{tmp_path / 'external-audit.db'}"
        with LandscapeDB.from_url(audit_url):
            pass
        monkeypatch.setattr(app.state.auth_audit_recorder, "landscape_url", audit_url)
        _use_provisioned_landscape(app, monkeypatch, url=audit_url)

        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                assert app.state.share_grants.policy.reopen_policy.shared

        app.state._session_engine_finalizer()
        assert dispose_calls == 1


class TestAwsEcsValidateOnlyStartup:
    """AWS startup must validate completely before persistent mutation."""

    @pytest.mark.parametrize("failure", ["plan01", "plan02"])
    def test_contract_or_target_failure_precedes_engine_and_probe(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        failure: str,
    ) -> None:
        overrides: dict[str, object]
        if failure == "plan01":
            overrides = {"host": "127.0.0.1"}
        else:
            overrides = {
                "session_db_url": "postgresql+psycopg://runtime@db/shared",
                "landscape_url": "postgresql+psycopg://runtime@db/shared",
            }
        settings = _aws_settings(tmp_path, **overrides)
        engine_calls = 0
        probe_calls = 0

        def build_engine(*_args: object, **_kwargs: object) -> Engine:
            nonlocal engine_calls
            engine_calls += 1
            pytest.fail("session engine constructed before contract gate")

        def probe(*_args: object, **_kwargs: object) -> None:
            nonlocal probe_calls
            probe_calls += 1

        monkeypatch.setattr(app_module, "create_session_engine", build_engine)
        monkeypatch.setattr(aws_ecs_startup_module, "validate_only_schema_or_raise", probe)

        with pytest.raises(AwsEcsStartupContractError):
            create_app(settings)

        assert engine_calls == 0
        assert probe_calls == 0

    @pytest.mark.parametrize("missing", ["data", "payload", "blob"])
    def test_missing_mounted_directory_precedes_engine_and_auth(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        missing: str,
    ) -> None:
        settings = _aws_settings(tmp_path)
        assert settings.payload_store_path is not None
        if missing == "data":
            (settings.data_dir / "blobs").rmdir()
            settings.data_dir.rmdir()
        elif missing == "payload":
            settings.payload_store_path.rmdir()
        else:
            (settings.data_dir / "blobs").rmdir()
        auth_db = settings.data_dir / "auth.db"
        engine_calls = 0

        def build_engine(*_args: object, **_kwargs: object) -> Engine:
            nonlocal engine_calls
            engine_calls += 1
            pytest.fail("session engine constructed before directory gate")

        monkeypatch.setattr(app_module, "create_session_engine", build_engine)

        with pytest.raises(AwsEcsStartupContractError) as exc_info:
            create_app(settings)

        expected_label = "payload_store" if missing == "payload" else missing
        assert expected_label in str(exc_info.value)
        assert str(settings.data_dir) not in str(exc_info.value)
        assert str(settings.payload_store_path) not in str(exc_info.value)
        assert engine_calls == 0
        assert auth_db.exists() is False

    @pytest.mark.parametrize("unsafe", ["symlink", "mode"])
    def test_unsafe_payload_directory_precedes_engine_and_auth(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        unsafe: str,
    ) -> None:
        settings = _aws_settings(tmp_path)
        assert settings.payload_store_path is not None
        if unsafe == "symlink":
            target = tmp_path / "payload-target"
            settings.payload_store_path.rmdir()
            target.mkdir(mode=0o700)
            settings.payload_store_path.symlink_to(target, target_is_directory=True)
        else:
            settings.payload_store_path.chmod(0o720)
        engine_calls = 0

        def build_engine(*_args: object, **_kwargs: object) -> Engine:
            nonlocal engine_calls
            engine_calls += 1
            pytest.fail("session engine constructed before directory gate")

        monkeypatch.setattr(app_module, "create_session_engine", build_engine)

        with pytest.raises(AwsEcsStartupContractError) as exc_info:
            create_app(settings)

        assert "payload_store" in str(exc_info.value)
        assert str(settings.payload_store_path) not in str(exc_info.value)
        assert engine_calls == 0
        assert (settings.data_dir / "auth.db").exists() is False

    @pytest.mark.parametrize("label", ["session_schema", "landscape_schema"])
    @pytest.mark.parametrize("state", ["MISSING", "PARTIAL", "STALE"])
    def test_noncurrent_schema_precedes_initializer_and_local_auth(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        label: external_state_startup_module.SchemaLabel,
        state: str,
    ) -> None:
        settings = _aws_settings(tmp_path)
        engine = create_engine("sqlite:///:memory:")
        initialize_calls = 0

        def reject(*_args: object, **_kwargs: object) -> None:
            raise AwsEcsSchemaNotReadyError(
                f"AWS ECS {label} is {state.lower()}. Run 'elspeth doctor aws-ecs' for full diagnostics.", label=label
            )

        def initialize(*_args: object, **_kwargs: object) -> None:
            nonlocal initialize_calls
            initialize_calls += 1
            pytest.fail("AWS startup must not initialize schema")

        monkeypatch.setattr(app_module, "create_session_engine", lambda *_args, **_kwargs: engine)
        monkeypatch.setattr(aws_ecs_startup_module, "validate_only_schema_or_raise", reject)
        monkeypatch.setattr(app_module, "initialize_session_schema", initialize)

        with pytest.raises(AwsEcsSchemaNotReadyError, match=label):
            create_app(settings)

        assert initialize_calls == 0
        assert (settings.data_dir / "auth.db").exists() is False

    @pytest.mark.parametrize(
        "error",
        [
            AwsEcsSchemaNotReadyError("connectivity exhausted", label="session_schema"),
            SchemaCompatibilityError("opaque schema detail"),
            RuntimeError("unexpected probe bug"),
            KeyboardInterrupt(),
        ],
    )
    def test_session_engine_disposed_once_on_every_validation_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error: BaseException,
    ) -> None:
        settings = _aws_settings(tmp_path)
        engine = create_engine("sqlite:///:memory:")
        original_dispose = engine.dispose
        dispose_calls = 0

        def dispose(*args: object, **kwargs: object) -> None:
            nonlocal dispose_calls
            dispose_calls += 1
            original_dispose(*args, **kwargs)

        def reject(*_args: object, **_kwargs: object) -> None:
            raise error

        monkeypatch.setattr(engine, "dispose", dispose)
        monkeypatch.setattr(app_module, "create_session_engine", lambda *_args, **_kwargs: engine)
        monkeypatch.setattr(aws_ecs_startup_module, "validate_only_schema_or_raise", reject)
        monkeypatch.setattr(
            app_module,
            "initialize_session_schema",
            lambda *_args, **_kwargs: pytest.fail("AWS startup must not initialize schema"),
        )

        with pytest.raises(type(error)):
            create_app(settings)

        assert dispose_calls == 1

    def test_schema_failure_precedes_local_auth_mutation(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = _aws_settings(tmp_path, auth_provider="local")
        engine = create_engine("sqlite:///:memory:")
        monkeypatch.setattr(app_module, "create_session_engine", lambda *_args, **_kwargs: engine)
        monkeypatch.setattr(
            app_module,
            "validate_only_schema_or_raise",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AwsEcsSchemaNotReadyError("session_schema; run doctor", label="session_schema")
            ),
            raising=False,
        )

        with pytest.raises(AwsEcsSchemaNotReadyError, match="doctor"):
            create_app(settings)

        assert (settings.data_dir / "auth.db").exists() is False

    def test_unsupported_session_driver_fails_contract_before_engine_with_static_diagnostic(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sentinel_driver = "sentinel_driver_raw_sqlalchemy_text"
        valid = _aws_settings(tmp_path)
        session_url = valid.get_session_db_url().replace("postgresql+psycopg:", f"postgresql+{sentinel_driver}:", 1)
        monkeypatch.setattr(app_module, "create_session_engine", lambda *_args, **_kwargs: pytest.fail("session engine constructed"))

        with capture_logs() as logs:
            with pytest.raises(ValidationError, match="unsupported_driver") as config_error:
                _aws_settings(tmp_path, session_db_url=session_url)
            assert config_error.value.errors()[0]["loc"] == ("session_db_url",)

            # Normal construction refuses this driver. Exercise the independent
            # startup checks with an unvalidated copy of otherwise valid settings.
            settings = valid.model_copy(update={"session_db_url": session_url})
            with pytest.raises(DeploymentConfigurationError, match=r"session_db_url.*unsupported_driver") as mode_error:
                create_app(settings)
            with pytest.raises(AwsEcsStartupContractError) as exc_info:
                aws_ecs_startup_module.enforce_aws_ecs_contract(settings, resolved_state_mode="external-postgresql")

        rendered = repr((config_error.value, mode_error.value, exc_info.value))
        assert "session_db_url" in str(exc_info.value)
        assert "Run 'elspeth doctor aws-ecs' for full diagnostics." in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert sentinel_driver not in rendered
        assert session_url not in rendered
        assert "Can't load plugin" not in rendered
        assert sentinel_driver not in repr(logs)
        assert session_url not in repr(logs)
        assert "Can't load plugin" not in repr(logs)

    def test_success_reuses_prevalidated_engine_and_installs_engine_then_runner_finalizers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = _aws_settings(tmp_path)
        engine = create_engine("sqlite:///:memory:")
        order: list[str] = []
        engine_calls: list[tuple[str, dict[str, object]]] = []
        finalizers: list[tuple[object, Callable[..., object], tuple[object, ...]]] = []
        mkdir_calls: list[Path] = []
        original_catalog = app_module.create_catalog_service
        original_mkdir = Path.mkdir

        def enforce(_settings: WebSettings, *, resolved_state_mode: str | None = None) -> None:
            assert resolved_state_mode == "external-postgresql"
            order.append("contract")

        def directories(_settings: WebSettings) -> None:
            order.append("directories")

        def build_engine(url: str, **kwargs: object) -> Engine:
            order.append("session_engine")
            engine_calls.append((url, kwargs))
            return engine

        def validate(_settings: WebSettings, passed_engine: Engine) -> None:
            order.append("schema")
            assert passed_engine is engine

        def catalog() -> object:
            order.append("catalog")
            return original_catalog()

        def finalize(owner: object, callback: Callable[..., object], *args: object, **_kwargs: object) -> object:
            finalizers.append((owner, callback, args))
            return object()

        def mkdir(path: Path, *args: object, **kwargs: object) -> None:
            mkdir_calls.append(path)
            original_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(aws_ecs_startup_module, "enforce_aws_ecs_contract", enforce)
        monkeypatch.setattr(aws_ecs_startup_module, "require_runtime_directories_mounted", directories)
        monkeypatch.setattr(app_module, "create_session_engine", build_engine)
        monkeypatch.setattr(aws_ecs_startup_module, "validate_only_schema_or_raise", validate)
        monkeypatch.setattr(app_module, "create_catalog_service", catalog)
        monkeypatch.setattr(app_module, "initialize_session_schema", lambda *_args: pytest.fail("initializer called"))
        monkeypatch.setattr(app_module.weakref, "finalize", finalize)
        monkeypatch.setattr(Path, "mkdir", mkdir)

        app = create_app(settings)

        assert order[:5] == ["contract", "directories", "session_engine", "schema", "catalog"]
        assert engine_calls == [
            (
                settings.session_db_url,
                {"connect_args": {"connect_timeout": 10}, "pool_size": 5, "max_overflow": 5, "pool_pre_ping": True},
            )
        ]
        assert app.state.session_engine is engine
        assert len(finalizers) == 3
        assert finalizers[0][0] is app
        assert finalizers[0][1] is app_module._dispose_session_engine
        # In-memory SQLite has no separate lease-upkeep pool.
        assert finalizers[0][2] == (engine, None)
        assert finalizers[1][0] is app
        assert finalizers[1][1] == app.state.auth_audit_recorder.close
        assert finalizers[1][2] == ()
        assert finalizers[2][0] is app
        assert finalizers[2][1] is app_module._close_readiness_runner
        assert finalizers[2][2] == (app.state.readiness_probe_runner,)
        assert settings.data_dir not in mkdir_calls
        assert settings.data_dir / "runs" not in mkdir_calls
        engine.dispose()

    def test_default_mode_keeps_creation_and_initializer_and_skips_aws_helpers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        data_dir = tmp_path / "default-data"
        settings = _settings(data_dir)
        original_initialize = app_module.initialize_session_schema
        initialize_calls = 0

        def initialize(engine: Engine) -> None:
            nonlocal initialize_calls
            initialize_calls += 1
            original_initialize(engine)

        monkeypatch.setattr(
            app_module,
            "enforce_aws_ecs_contract",
            lambda *_args: pytest.fail("AWS contract helper called in default mode"),
            raising=False,
        )
        monkeypatch.setattr(
            app_module,
            "require_runtime_directories_mounted",
            lambda *_args: pytest.fail("AWS directory helper called in default mode"),
            raising=False,
        )
        monkeypatch.setattr(
            app_module,
            "validate_only_schema_or_raise",
            lambda *_args: pytest.fail("AWS schema helper called in default mode"),
            raising=False,
        )
        monkeypatch.setattr(app_module, "initialize_session_schema", initialize)

        app = create_app(settings)

        assert data_dir.is_dir()
        assert (data_dir / "runs").is_dir()
        assert initialize_calls == 1
        app.state.session_engine.dispose()


class TestBootPrimeOpenRouterCatalogGate:
    """elspeth-c67ba40e4a: boot catalog prime follows configured LLM providers.

    A deployment must not egress to providers it has not configured: the
    boot-time OpenRouter ``/models`` prime runs only when a configured LLM
    profile binds the ``openrouter`` provider. Bedrock-only (AWS ECS via
    the task role) and profile-less deployments skip the prime entirely —
    no request to openrouter.ai — and serve the bundled litellm fallback.
    """

    _OPENROUTER_PROFILE: ClassVar[dict[str, str]] = {
        "provider": "openrouter",
        "model": "openai/gpt-5-mini",
        "credential_scope": "server",
        "credential_ref": "OPENROUTER_API_KEY",
    }
    _BEDROCK_PROFILE: ClassVar[dict[str, str]] = {
        "provider": "bedrock",
        "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
        "region_name": "ap-southeast-2",
    }

    def _run_boot_prime(self, settings: WebSettings, monkeypatch, *, prime_result: bool = True) -> tuple[int, list[dict]]:
        """Run the boot-prime helper with the live prime mocked out.

        Returns ``(prime_call_count, captured_logs)``. The mock replaces
        ``prime_openrouter_catalog_from_live`` on the app module so no
        real HTTP request can occur regardless of the gate's decision.
        """
        calls: list[object] = []

        async def _fake_prime(*, http_get: object) -> bool:
            calls.append(http_get)
            return prime_result

        monkeypatch.setattr(app_module, "prime_openrouter_catalog_from_live", _fake_prime)
        with capture_logs() as logs:
            asyncio.run(app_module._boot_prime_openrouter_catalog(settings))
        return len(calls), logs

    def _event(self, logs: list[dict], event: str) -> dict:
        matches = [entry for entry in logs if entry["event"] == event]
        assert len(matches) == 1, f"expected exactly one {event!r} log, got {logs!r}"
        return matches[0]

    def test_bedrock_only_deployment_skips_prime(self, tmp_path, monkeypatch) -> None:
        settings = _settings(
            tmp_path,
            llm_profiles={"llm-default": dict(self._BEDROCK_PROFILE)},
            default_llm_profile="llm-default",
        )
        prime_calls, logs = self._run_boot_prime(settings, monkeypatch)

        assert prime_calls == 0
        skipped = self._event(logs, "openrouter_catalog_boot_prime_skipped")
        assert skipped["configured_llm_providers"] == ("bedrock",)
        assert not any(entry["event"] == "openrouter_catalog_boot_prime_complete" for entry in logs)

    def test_no_llm_profiles_skips_prime(self, tmp_path, monkeypatch) -> None:
        settings = _settings(tmp_path)
        prime_calls, logs = self._run_boot_prime(settings, monkeypatch)

        assert prime_calls == 0
        skipped = self._event(logs, "openrouter_catalog_boot_prime_skipped")
        assert skipped["configured_llm_providers"] == ()

    def test_openrouter_deployment_primes(self, tmp_path, monkeypatch) -> None:
        settings = _settings(
            tmp_path,
            llm_profiles={"tutorial": dict(self._OPENROUTER_PROFILE)},
            default_llm_profile="tutorial",
        )
        prime_calls, logs = self._run_boot_prime(settings, monkeypatch)

        assert prime_calls == 1
        self._event(logs, "openrouter_catalog_boot_prime_complete")
        assert not any(entry["event"] == "openrouter_catalog_boot_prime_skipped" for entry in logs)

    def test_mixed_providers_primes_once(self, tmp_path, monkeypatch) -> None:
        settings = _settings(
            tmp_path,
            llm_profiles={
                "tutorial": dict(self._OPENROUTER_PROFILE),
                "bedrock-task-role": dict(self._BEDROCK_PROFILE),
            },
            default_llm_profile="tutorial",
        )
        prime_calls, logs = self._run_boot_prime(settings, monkeypatch)

        assert prime_calls == 1
        self._event(logs, "openrouter_catalog_boot_prime_complete")

    def test_failed_prime_logs_fallback_warning(self, tmp_path, monkeypatch) -> None:
        settings = _settings(
            tmp_path,
            llm_profiles={"tutorial": dict(self._OPENROUTER_PROFILE)},
            default_llm_profile="tutorial",
        )
        prime_calls, logs = self._run_boot_prime(settings, monkeypatch, prime_result=False)

        assert prime_calls == 1
        failed = self._event(logs, "openrouter_catalog_boot_prime_failed")
        assert failed["log_level"] == "warning"

    @pytest.mark.timing_sensitive
    def test_slow_drip_prime_is_bounded_by_a_total_deadline(self, tmp_path, monkeypatch) -> None:
        """A response that never stalls long enough for httpx's per-read timeout still ends at the deadline.

        httpx's read timeout bounds each wait for a chunk, not the whole
        response, so a trickling body is bounded only by the prime's own
        total deadline. The fake prime keeps making progress for 2 s; the
        deadline is shrunk to 0.1 s.
        """
        settings = _settings(
            tmp_path,
            llm_profiles={"tutorial": dict(self._OPENROUTER_PROFILE)},
            default_llm_profile="tutorial",
        )
        finished: list[bool] = []

        async def _dripping_prime(*, http_get: object) -> bool:
            for _ in range(40):
                await asyncio.sleep(0.05)
            finished.append(True)
            return True

        monkeypatch.setattr(app_module, "prime_openrouter_catalog_from_live", _dripping_prime)
        monkeypatch.setattr(app_module, "_OPENROUTER_CATALOG_PRIME_DEADLINE_SECONDS", 0.1)
        started = time.monotonic()
        with capture_logs() as logs:
            asyncio.run(app_module._boot_prime_openrouter_catalog(settings))
        elapsed = time.monotonic() - started

        assert elapsed < 1.0
        assert finished == []
        failed = self._event(logs, "openrouter_catalog_boot_prime_failed")
        assert failed["log_level"] == "warning"
        assert failed["failure_class"] == "PrimeDeadlineExceeded"
        assert failed["deadline_seconds"] == 0.1
        assert not any(entry["event"] == "openrouter_catalog_boot_prime_complete" for entry in logs)


class TestWebInstanceMembershipWiring:
    """The web_instances writer is wired through the lifespan and the readiness route (6b-2)."""

    def test_sqlite_app_owns_a_single_process_membership_and_the_draining_signal(self, tmp_path) -> None:
        app = create_app(_settings(tmp_path))
        assert type(app.state.web_instance_membership) is SingleProcessWebInstanceMembership
        assert type(app.state.instance_draining) is threading.Event
        assert app.state.instance_draining is app.state.web_instance_membership.draining
        assert not app.state.instance_draining.is_set()

    @pytest.mark.asyncio
    async def test_lifespan_starts_membership_and_drains_as_the_first_act_of_shutdown(self, tmp_path) -> None:
        class _SpyMembership(WebInstanceMembership):
            """Records the lifespan's calls; the concrete arms are slotted and final."""

            __slots__ = ("order",)

            def __init__(self, instance_draining: threading.Event) -> None:
                super().__init__(instance_draining=instance_draining)
                self.order: list[str] = []

            async def start(self) -> None:
                self.order.append("start")

            async def begin_drain(self) -> MembershipShutdownOutcome:
                self.order.append("begin_drain")
                self._draining.set()
                return MembershipShutdownOutcome.NO_MEMBERSHIP

            async def stop(self) -> MembershipShutdownOutcome:
                self.order.append("stop")
                return MembershipShutdownOutcome.NO_MEMBERSHIP

        app = create_app(_settings(tmp_path, composer_boot_probe_enabled=False))
        spy = _SpyMembership(app.state.instance_draining)
        app.state.web_instance_membership = spy
        assert app.state.instance_draining is spy.draining
        with _lifespan_clients(_StaticAsyncClient([])):
            async with lifespan(app):
                assert spy.order == ["start"]
                assert not app.state.instance_draining.is_set()
        assert spy.order == ["start", "begin_drain", "stop"]
        assert app.state.instance_draining.is_set()

    def test_ready_route_passes_the_process_draining_signal(self, tmp_path, monkeypatch) -> None:
        app = create_app(_settings(tmp_path))
        seen: dict[str, object] = {}

        async def capture(*_args: object, **kwargs: object) -> ReadinessReport:
            seen.update(kwargs)
            return ReadinessReport(True, tuple(ReadinessCheck(name, True, "ok") for name in READINESS_CHECK_NAMES))

        monkeypatch.setattr(app_module, "readiness_report", capture)
        assert TestClient(app).get("/api/ready").status_code == 200
        assert seen["instance_draining"] is app.state.instance_draining
