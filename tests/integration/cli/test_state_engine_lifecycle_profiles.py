"""Actual CLI-hosted follower composition and runtime-context evidence."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.engine import Engine
from typer.testing import CliRunner

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts import FrameworkBugError, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import SchedulerEventType, TokenWorkStatus
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.config import RateLimitSettings
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import (
    checkpoints_table,
    node_states_table,
    run_attributions_table,
    run_coordination_table,
    run_sources_table,
    run_workers_table,
    runs_table,
    scheduler_events_table,
    token_outcomes_table,
    token_work_items_table,
)
from elspeth.core.payload_ledger.dependencies import PayloadDependencyPlan
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.core.rate_limit import RateLimitRegistry
from elspeth.engine.orchestrator import Orchestrator
from elspeth.plugins.sinks.json_sink import JSONSink
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.rate_limit_authority import RepositoryRateLimitAuthority
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.progress import ProgressBroadcaster
from elspeth.web.execution.schemas import ValidationReadiness, ValidationResult
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, WebPluginPolicy
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry
from elspeth.web.sessions.protocol import CompositionStateRecord
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.e2e.recovery.test_follower_join_and_drain import (
    _GUARD_LIVE_SEAT_WINDOW_SECONDS,
    _build_runtime_graph,
    _real_follower_settings_text,
    _seed_real_follower_ready_item,
)
from tests.e2e.recovery.test_suspended_winner_fences import _work_item
from tests.helpers import execution_custody
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.secret_audit import scoped_secret_service_without_secrets
from tests.helpers.web_cli_profile import create_profile_session

execution_fixture = execution_custody.execution_fixture


if TYPE_CHECKING:
    from scripts.state_engine_profile_reporter import RuntimeProfileReporter


async def _wait_for(predicate: Any, *, timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, message
        await asyncio.sleep(0.01)


class _CliProfileCustodyUnknown(AssertionError):
    """Keep dependent resources rooted until actual execution owners are joined."""

    def __init__(self, execution_fixture, service, db, lease_stack, session_engine) -> None:
        super().__init__("INCONCLUSIVE: CLI profile cleanup has unresolved execution ownership")
        self.execution_fixture = execution_fixture
        self.service = service
        self.db = db
        self.lease_stack = lease_stack
        self.session_engine = session_engine


async def _close_cli_profile_resources(
    leader_release: threading.Event,
    execution_fixture: ExecutionTestCustody,
    service: ExecutionServiceImpl,
    session_operation_lease: SessionOperationLease,
    db: LandscapeDB | None,
    lease_stack: contextlib.AsyncExitStack,
    session_engine: Engine,
    primary: BaseException | None,
) -> None:
    failures: list[BaseException] = []
    try:
        leader_release.set()
    except BaseException as original:
        failures.append(original)
    caller_close = False
    phase_known = False
    try:
        obligation = session_operation_lease.execution_obligation
        if obligation is None:
            raise AssertionError("CLI fixture lost actual admitted execution obligation")
        caller_close = not obligation.completion_required
        phase_known = True
    except BaseException as original:
        failures.append(original)
    if caller_close:
        try:
            await lease_stack.aclose()
        except BaseException as original:
            failures.append(original)
    try:
        await execution_fixture.shutdown_service(service)
    except BaseException as original:
        failures.append(original)
    registry = service.execution_lease_release_registry
    joined = False
    try:
        joined = phase_known and registry.executor_join_physically_observed and not registry.has_pending_physical_owners()
    except BaseException as original:
        failures.append(original)
    if joined:
        if db is not None:
            try:
                db.close()
            except BaseException as original:
                failures.append(original)
        if not caller_close:
            try:
                await lease_stack.aclose()
            except BaseException as original:
                failures.append(original)
        try:
            session_engine.dispose()
        except BaseException as original:
            failures.append(original)
    else:
        failures.append(_CliProfileCustodyUnknown(execution_fixture, service, db, lease_stack, session_engine))
    if failures:
        roots = ([primary] if primary is not None else []) + failures
        if len(roots) == 1:
            raise roots[0]
        raise BaseExceptionGroup("CLI profile body and owned cleanup originals", roots) from None


@pytest.mark.timeout(120)
@pytest.mark.asyncio
async def test_web_execution_service_leader_and_actual_cli_follower_share_full_runtime_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, execution_fixture: ExecutionTestCustody
) -> None:
    """A web service leader and real CLI follower compose one fenced run."""
    from elspeth.cli import app

    processing_yaml = """
gates:
  - name: fork_row
    input: processing
    condition: "True"
    on_error: discard
    routes: {"true": fork, "false": discard}
    fork_to: [branch_a, branch_b]
"""
    input_path = tmp_path / "real-follower-input.jsonl"
    input_path.write_text(json.dumps({"id": 1, "value": 10}) + "\n", encoding="utf-8")
    output_a_path = tmp_path / "real-follower-output-a.jsonl"
    output_b_path = tmp_path / "real-follower-output-b.jsonl"
    settings_text = f"""
sources:
  rows:
    plugin: json
    on_success: processing
    options:
      path: {json.dumps(str(input_path))}
      format: jsonl
      on_validation_failure: discard
      schema:
        mode: observed
{processing_yaml}
sinks:
  branch_a:
    plugin: json
    on_write_failure: discard
    options:
      path: {json.dumps(str(output_a_path))}
      format: jsonl
      schema:
        mode: observed
  branch_b:
    plugin: json
    on_write_failure: discard
    options:
      path: {json.dumps(str(output_b_path))}
      format: jsonl
      schema:
        mode: observed
landscape:
  url: sqlite:///{tmp_path / "real-follower-audit.db"}
payload_store:
  backend: filesystem
  base_path: {tmp_path / "real-follower-payloads"}
"""
    settings_path = tmp_path / "settings.yaml"
    settings_path.write_text(settings_text, encoding="utf-8")
    settings = load_settings_from_yaml_string(settings_text)

    session_id = uuid4()
    state_id = uuid4()
    run_uuid = uuid4()
    state_record = CompositionStateRecord(
        id=state_id,
        session_id=session_id,
        version=1,
        sources={
            "rows": {
                "plugin": "json",
                "on_success": "processing",
                "on_validation_failure": "discard",
                "options": {"schema": {"mode": "observed"}},
            }
        },
        source=None,
        nodes=[
            {
                "id": "fork_row",
                "node_type": "gate",
                "plugin": None,
                "input": "processing",
                "on_success": None,
                "on_error": "discard",
                "options": {},
                "condition": "True",
                "routes": {"true": "fork", "false": "discard"},
                "fork_to": ["branch_a", "branch_b"],
            }
        ],
        edges=[],
        outputs=[
            {
                "name": "branch_a",
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {"format": "jsonl", "schema": {"mode": "observed"}},
            },
            {
                "name": "branch_b",
                "plugin": "json",
                "on_write_failure": "discard",
                "options": {"format": "jsonl", "schema": {"mode": "observed"}},
            },
        ],
        metadata_={"name": "Task 10 web leader profile", "description": ""},
        is_valid=True,
        validation_errors=None,
        created_at=datetime.now(UTC),
        derived_from_state_id=None,
        composer_meta=None,
    )

    web_settings = SimpleNamespace(
        deployment_target="default",
        deployment_state_mode="sqlite-single",
        workflow_governance="off",
        landscape_url=settings.landscape.url,
        landscape_passphrase=None,
        payload_store_path=settings.payload_store.base_path,
        data_dir=tmp_path,
        execution_rate_limit=RateLimitSettings(),
        get_landscape_url=lambda: settings.landscape.url,
        get_payload_store_path=lambda: settings.payload_store.base_path,
        get_session_db_url=lambda: f"sqlite:///{tmp_path / 'sessions.db'}",
        secret_wiring_allowlist=(),
    )
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    session_engine, session_service, session_id = await create_profile_session(
        tmp_path,
        state=state_record,
        run_id=run_uuid,
        snapshot=snapshot,
        user_id="task10-web-user",
    )
    web_policy = WebPluginPolicy(
        schema_version=1,
        required=snapshot.available,
        configured_optional=frozenset(),
        authorized=snapshot.available,
        preferences=(),
        control_modes=snapshot.control_modes,
        plugin_code_identities=(),
        power_automate_allowed_origins=snapshot.power_automate_allowed_origins,
        policy_hash=snapshot.policy_hash,
    )
    loop = asyncio.get_running_loop()
    service = execution_fixture.bind(
        ExecutionServiceImpl(
            loop=loop,
            broadcaster=ProgressBroadcaster(loop),
            settings=cast(Any, web_settings),
            session_service=session_service,
            yaml_generator=SimpleNamespace(generate_yaml=lambda _state: settings_text),
            telemetry=build_sessions_telemetry(),
            blob_service=None,
            secret_service=scoped_secret_service_without_secrets(session_engine),
            plugin_snapshot_factory=lambda _user_id: snapshot,
            operator_profile_registry=MagicMock(spec=OperatorProfileRegistry, configured_profiles=frozenset()),
            web_plugin_policy=web_policy,
            catalog=catalog,
            execution_lease_release_registry=execution_fixture.registry(execution_fixture.loop),
            rate_limit_authority=RepositoryRateLimitAuthority(session_engine, signing_key=b"profile-rate-limit-test-key-0001"),
        )
    )
    service.set_openrouter_catalog_snapshot(sha256="0" * 64, source="bundled")

    valid_preflight = ValidationResult(
        is_valid=True,
        checks=[],
        errors=[],
        readiness=ValidationReadiness(
            authoring_valid=True,
            execution_ready=True,
            completion_ready=True,
            blockers=[],
        ),
    )

    async def accept_state_preflight(*_args: Any, **_kwargs: Any) -> ValidationResult:
        return valid_preflight

    monkeypatch.setattr(service, "_authoritative_state_preflight", accept_state_preflight)

    leader_blocked = threading.Event()
    leader_release = threading.Event()
    lifecycle: dict[int, list[str]] = {}
    contexts: dict[int, PluginContext] = {}
    leader_thread_id: int | None = None
    commit_thread_ids: list[int] = []
    real_start = JSONSink.on_start
    real_complete = JSONSink.on_complete
    real_close = JSONSink.close
    real_commit = JSONSink.commit_effect

    def observed_start(self: JSONSink, ctx: Any) -> None:
        lifecycle[id(self)] = ["start"]
        contexts[id(self)] = ctx
        real_start(self, ctx)

    def observed_complete(self: JSONSink, ctx: Any) -> None:
        lifecycle[id(self)].append("complete")
        real_complete(self, ctx)

    def observed_close(self: JSONSink) -> None:
        if id(self) in lifecycle:
            lifecycle[id(self)].append("close")
        real_close(self)

    def observed_commit(self: JSONSink, plan: Any, ctx: Any) -> Any:
        commit_thread_ids.append(threading.get_ident())
        return real_commit(self, plan, ctx)

    monkeypatch.setattr(JSONSink, "on_start", observed_start)
    monkeypatch.setattr(JSONSink, "on_complete", observed_complete)
    monkeypatch.setattr(JSONSink, "close", observed_close)
    monkeypatch.setattr(JSONSink, "commit_effect", observed_commit)

    real_claim_ready = TokenSchedulerRepository.claim_ready

    def pause_leader_before_second_claim(
        self: TokenSchedulerRepository,
        *,
        member_token: WorkerMembershipToken,
        lease_owner: str,
        lease_seconds: int,
    ) -> Any:
        nonlocal leader_thread_id
        run_id = member_token.run_id
        with self._engine.connect() as conn:
            role = conn.execute(
                select(run_workers_table.c.role).where(
                    run_workers_table.c.run_id == run_id,
                    run_workers_table.c.worker_id == lease_owner,
                )
            ).scalar_one_or_none()
            fork_branch_ready = (
                conn.execute(
                    select(token_work_items_table.c.work_item_id).where(
                        token_work_items_table.c.run_id == run_id,
                        token_work_items_table.c.status == TokenWorkStatus.READY.value,
                    )
                ).first()
                is not None
            )
        if role == "leader" and fork_branch_ready:
            leader_thread_id = threading.get_ident()
            leader_blocked.set()
            assert leader_release.wait(30), "web leader was never released after follower hand-off"
        return real_claim_ready(
            self,
            member_token=member_token,
            lease_owner=lease_owner,
            lease_seconds=lease_seconds,
        )

    monkeypatch.setattr(TokenSchedulerRepository, "claim_ready", pause_leader_before_second_claim)

    submitted: list[Any] = []
    assert service._executor is not None
    real_submit = service._executor.submit

    def capture_submit(*args: Any, **kwargs: Any) -> Any:
        future = real_submit(*args, **kwargs)
        submitted.append(future)
        return future

    monkeypatch.setattr(service._executor, "submit", capture_submit)

    # The leader and session writes share the real durable EXECUTE authority.
    lease_stack = contextlib.AsyncExitStack()
    session_operation_lease = await SessionOperationLease.acquire(
        session_service.session_operation_authority,
        session_id=session_id,
        operation_kind=SessionOperationKind.EXECUTE,
        owner_instance_id=session_service.session_operation_owner_instance_id,
        lease_seconds=300,
        execution_obligation=service.execution_lease_release_registry.admit(
            session_service.session_operation_authority,
            session_id=session_id,
            owner_instance_id=session_service.session_operation_owner_instance_id,
            lease_seconds=300,
        ),
    )
    lease_stack.push_async_callback(session_operation_lease.close)
    try:
        launched_run_id = await service.execute(
            session_id,
            session_operation_lease=session_operation_lease,
            user_id="task10-web-user",
            auth_provider_type="local",
        )
        run_id = str(launched_run_id)
        assert launched_run_id == run_uuid
        assert len(submitted) == 1
        assert await run_sync_in_worker(leader_blocked.wait, 10), "ExecutionService leader never paused before a fork-branch claim"

        db = LandscapeDB.from_url(settings.landscape.url)
    except BaseException:
        await _close_cli_profile_resources(
            leader_release, execution_fixture, service, session_operation_lease, None, lease_stack, session_engine, sys.exc_info()[1]
        )
        raise

    try:
        with db.engine.connect() as conn:
            live_run = conn.execute(select(runs_table.c.status).where(runs_table.c.run_id == run_id)).scalar_one()
            live_source = conn.execute(select(run_sources_table.c.lifecycle_state).where(run_sources_table.c.run_id == run_id)).scalar_one()
            live_seat = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == run_id)).mappings().one()
            live_workers = conn.execute(select(run_workers_table).where(run_workers_table.c.run_id == run_id)).mappings().all()
            live_checkpoints = (
                conn.execute(select(checkpoints_table.c.sequence_number).where(checkpoints_table.c.run_id == run_id)).scalars().all()
            )

        assert live_run == RunStatus.RUNNING.value
        assert live_source == "loading"
        assert live_seat["leader_worker_id"] is not None
        leader_worker_id = str(live_seat["leader_worker_id"])
        assert live_seat["leader_epoch"] == 1
        assert live_seat["leader_heartbeat_expires_at"] is not None
        assert [(row["worker_id"], row["role"], row["status"]) for row in live_workers] == [(leader_worker_id, "leader", "active")]
        assert live_checkpoints == [0]

        before_sinks = {
            output_a_path: output_a_path.read_bytes() if output_a_path.exists() else b"",
            output_b_path: output_b_path.read_bytes() if output_b_path.exists() else b"",
        }
        cli_task = asyncio.create_task(
            run_sync_in_worker(
                CliRunner().invoke,
                app,
                [
                    "join",
                    run_id,
                    "--settings",
                    str(session_service.profile_settings_path),
                    "--database",
                    str(tmp_path / "real-follower-audit.db"),
                    "--format",
                    "json",
                ],
            )
        )

        def follower_handoff_committed() -> bool:
            with db.engine.connect() as conn:
                return (
                    conn.execute(
                        select(scheduler_events_table.c.event_id).where(
                            scheduler_events_table.c.run_id == run_id,
                            scheduler_events_table.c.event_type == SchedulerEventType.MARK_PENDING_SINK.value,
                            scheduler_events_table.c.caller_owner != leader_worker_id,
                        )
                    ).first()
                    is not None
                )

        await _wait_for(
            follower_handoff_committed,
            timeout=15,
            message="actual CLI follower never committed its leader-only sink hand-off",
        )
        with db.engine.connect() as conn:
            follower_token_id = (
                conn.execute(
                    select(scheduler_events_table.c.token_id)
                    .where(
                        scheduler_events_table.c.run_id == run_id,
                        scheduler_events_table.c.event_type == SchedulerEventType.MARK_PENDING_SINK.value,
                        scheduler_events_table.c.caller_owner != leader_worker_id,
                    )
                    .order_by(scheduler_events_table.c.token_id)
                )
                .scalars()
                .first()
            )
            assert follower_token_id is not None
            token_id = str(follower_token_id)
        item_at_handoff = _work_item(db, token_id)
        assert item_at_handoff["status"] == TokenWorkStatus.PENDING_SINK.value
        assert {
            output_a_path: output_a_path.read_bytes() if output_a_path.exists() else b"",
            output_b_path: output_b_path.read_bytes() if output_b_path.exists() else b"",
        } == before_sinks

        with db.engine.connect() as conn:
            workers_at_handoff = conn.execute(
                select(run_workers_table.c.worker_id, run_workers_table.c.role, run_workers_table.c.status).where(
                    run_workers_table.c.run_id == run_id
                )
            ).all()
        assert len(workers_at_handoff) == 2
        follower_worker_id = next(row.worker_id for row in workers_at_handoff if row.role == "follower")
        assert {(row.role, row.status) for row in workers_at_handoff} == {("leader", "active"), ("follower", "active")}

        leader_release.set()
        cli_result = await asyncio.wait_for(cli_task, timeout=30)
        await asyncio.wait_for(asyncio.wrap_future(submitted[0]), timeout=30)

        assert cli_result.exit_code == 0, cli_result.output
        assert len(lifecycle) == 4
        assert all(events == ["start", "complete", "close"] for events in lifecycle.values())
        for plugin_ctx in contexts.values():
            assert plugin_ctx.rate_limit_registry is not None
            assert plugin_ctx.concurrency_config is not None
            assert plugin_ctx.shutdown_event is not None
        assert leader_thread_id is not None
        assert commit_thread_ids == [leader_thread_id, leader_thread_id]

        item = _work_item(db, token_id)
        assert item["status"] == TokenWorkStatus.TERMINAL.value

        with db.engine.connect() as conn:
            finished_run = conn.execute(select(runs_table).where(runs_table.c.run_id == run_id)).mappings().one()
            finished_source = conn.execute(
                select(run_sources_table.c.lifecycle_state).where(run_sources_table.c.run_id == run_id)
            ).scalar_one()
            finished_seat = conn.execute(select(run_coordination_table).where(run_coordination_table.c.run_id == run_id)).mappings().one()
            states = (
                conn.execute(
                    select(node_states_table.c.status).where(
                        node_states_table.c.run_id == run_id,
                        node_states_table.c.token_id == token_id,
                    )
                )
                .scalars()
                .all()
            )
            outcome = conn.execute(
                select(
                    token_outcomes_table.c.outcome,
                    token_outcomes_table.c.path,
                    token_outcomes_table.c.completed,
                    token_outcomes_table.c.sink_name,
                ).where(
                    token_outcomes_table.c.run_id == run_id,
                    token_outcomes_table.c.token_id == token_id,
                )
            ).one()
            all_outcomes = conn.execute(
                select(
                    token_outcomes_table.c.outcome,
                    token_outcomes_table.c.path,
                    token_outcomes_table.c.completed,
                    token_outcomes_table.c.sink_name,
                )
                .where(token_outcomes_table.c.run_id == run_id)
                .order_by(token_outcomes_table.c.sink_name)
            ).all()
            events = conn.execute(
                select(
                    scheduler_events_table.c.event_type,
                    scheduler_events_table.c.caller_owner,
                )
                .where(
                    scheduler_events_table.c.run_id == run_id,
                    scheduler_events_table.c.token_id == token_id,
                )
                .order_by(scheduler_events_table.c.seq)
            ).all()
            followers = conn.execute(
                select(run_workers_table.c.worker_id, run_workers_table.c.status).where(
                    run_workers_table.c.run_id == run_id,
                    run_workers_table.c.role == "follower",
                )
            ).all()
            all_workers = conn.execute(
                select(run_workers_table.c.worker_id, run_workers_table.c.role, run_workers_table.c.status).where(
                    run_workers_table.c.run_id == run_id
                )
            ).all()
            remaining_checkpoints = (
                conn.execute(select(checkpoints_table.c.checkpoint_id).where(checkpoints_table.c.run_id == run_id)).scalars().all()
            )
            attribution = conn.execute(
                select(
                    run_attributions_table.c.initiated_by_user_id,
                    run_attributions_table.c.auth_provider_type,
                ).where(run_attributions_table.c.run_id == run_id)
            ).one()

        assert finished_run["status"] == RunStatus.COMPLETED.value
        assert finished_source == "exhausted"
        assert finished_seat["leader_worker_id"] is None
        assert finished_seat["leader_heartbeat_expires_at"] is None
        assert finished_seat["leader_epoch"] == 1
        assert sorted((row.worker_id, row.role, row.status) for row in all_workers) == sorted(
            [
                (leader_worker_id, "leader", "departed"),
                (follower_worker_id, "follower", "departed"),
            ]
        )
        assert remaining_checkpoints == []
        assert "completed" in states
        assert tuple(outcome) in {
            (TerminalOutcome.SUCCESS.value, TerminalPath.DEFAULT_FLOW.value, 1, "branch_a"),
            (TerminalOutcome.SUCCESS.value, TerminalPath.DEFAULT_FLOW.value, 1, "branch_b"),
        }
        assert [tuple(row) for row in all_outcomes] == [
            (TerminalOutcome.TRANSIENT.value, TerminalPath.FORK_PARENT.value, 1, None),
            (TerminalOutcome.SUCCESS.value, TerminalPath.DEFAULT_FLOW.value, 1, "branch_a"),
            (TerminalOutcome.SUCCESS.value, TerminalPath.DEFAULT_FLOW.value, 1, "branch_b"),
        ]
        assert [event.event_type for event in events] == [
            SchedulerEventType.ENQUEUE.value,
            SchedulerEventType.CLAIM_READY.value,
            SchedulerEventType.MARK_PENDING_SINK.value,
            SchedulerEventType.CLAIM_PENDING_SINK.value,
            SchedulerEventType.MARK_PENDING_SINK_TERMINAL.value,
        ]
        assert [(row.worker_id, row.status) for row in followers] == [(follower_worker_id, "departed")]
        assert [event.caller_owner for event in events] == [
            None,
            follower_worker_id,
            follower_worker_id,
            leader_worker_id,
            leader_worker_id,
        ]
        assert tuple(attribution) == ("task10-web-user", "local")
        assert [json.loads(line) for line in output_a_path.read_text(encoding="utf-8").splitlines()] == [{"id": 1, "value": 10}]
        assert [json.loads(line) for line in output_b_path.read_text(encoding="utf-8").splitlines()] == [{"id": 1, "value": 10}]

        persisted_run = await session_service.get_run(run_uuid)
        assert persisted_run.status == "completed"
        assert persisted_run.error is None
        assert persisted_run.rows_processed == 1
        assert persisted_run.rows_succeeded == 2
        assert persisted_run.rows_failed == 0
        assert persisted_run.rows_routed_success == 0
        assert persisted_run.rows_routed_failure == 0
        assert persisted_run.rows_quarantined == 0

        if request.config.pluginmanager.hasplugin("scripts.state_engine_profile_reporter"):
            reporter = cast("RuntimeProfileReporter", request.getfixturevalue("state_engine_profile"))
            raw = db.engine.raw_connection()
            try:
                connection = raw.driver_connection
                assert isinstance(connection, sqlite3.Connection)
                assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
                reporter.observe_sqlite(
                    connection,
                    deployment="web-hosted-leader-plus-same-host-cli-followers",
                )
            finally:
                raw.close()

    finally:
        await _close_cli_profile_resources(
            leader_release, execution_fixture, service, session_operation_lease, db, lease_stack, session_engine, sys.exc_info()[1]
        )


@pytest.mark.timeout(120)
def test_actual_cli_join_exceptional_traversal_departs_and_cleans_plugins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Tier-1 traversal failure still tears down lifecycle and membership."""
    from elspeth.cli import app

    processing_yaml = """
transforms:
  - name: process_row
    plugin: passthrough
    input: processing
    on_success: output
    on_error: discard
    options:
      schema:
        mode: observed
"""
    settings_text = _real_follower_settings_text(tmp_path, processing_yaml=processing_yaml)
    settings_path = tmp_path / "settings.yaml"
    settings_path.write_text(settings_text, encoding="utf-8")
    settings = load_settings_from_yaml_string(settings_text)

    _plugins, graph, config = _build_runtime_graph(settings)
    db = LandscapeDB.from_url(settings.landscape.url)
    payload_store = FilesystemPayloadStore(settings.payload_store.base_path)
    with contextlib.closing(RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings.rate_limit))) as registry:
        leader = Orchestrator(db, rate_limit_registry=registry)
        result = leader.run(config, graph=graph, settings=settings, payload_store=payload_store)
    run_id = result.run_id
    binding = require_ready_payload_root(db, payload_store.base_path)
    with db.engine.begin() as conn:
        conn.execute(update(runs_table).where(runs_table.c.run_id == run_id).values(status=RunStatus.RUNNING.value, completed_at=None))
    leader_token = RunCoordinationRepository(db.engine).acquire_run_leadership(
        run_id=run_id,
        worker_id=f"worker:{run_id}:exceptional-leader",
        window_seconds=_GUARD_LIVE_SEAT_WINDOW_SECONDS,
        entry_point="resume",
        payload_binding=binding,
    )
    leader_store = RunPayloadStore.resume(db, binding=binding, token=leader_token, dependencies=PayloadDependencyPlan.from_graph(graph))
    target_node_id = graph.get_next_node(graph.get_sources()[0])
    assert target_node_id is not None
    token_id = _seed_real_follower_ready_item(
        db=db,
        factory=RecorderFactory(db, payload_store=leader_store),
        run_id=run_id,
        row_data={"id": 5, "value": 50},
        target_node_id=str(target_node_id),
        target_step_index=graph.get_node_step_map()[target_node_id],
    )

    lifecycle: list[str] = []
    real_start = PassThrough.on_start
    real_complete = PassThrough.on_complete
    real_close = PassThrough.close

    def observed_start(self: PassThrough, ctx: PluginContext) -> None:
        lifecycle.append("start")
        real_start(self, ctx)

    def fail_process(self: PassThrough, row: Any, ctx: Any) -> Any:
        del self, row, ctx
        raise FrameworkBugError("injected follower traversal integrity failure")

    def observed_complete(self: PassThrough, ctx: PluginContext) -> None:
        lifecycle.append("complete")
        real_complete(self, ctx)

    def observed_close(self: PassThrough) -> None:
        lifecycle.append("close")
        real_close(self)

    monkeypatch.setattr(PassThrough, "on_start", observed_start)
    monkeypatch.setattr(PassThrough, "process", fail_process)
    monkeypatch.setattr(PassThrough, "on_complete", observed_complete)
    monkeypatch.setattr(PassThrough, "close", observed_close)

    cli_result = CliRunner().invoke(
        app,
        [
            "join",
            run_id,
            "--settings",
            str(settings_path),
            "--database",
            str(tmp_path / "real-follower-audit.db"),
            "--format",
            "json",
        ],
    )

    try:
        assert cli_result.exit_code == 4, cli_result.output
        assert "FrameworkBugError" in cli_result.output
        assert lifecycle == ["start", "complete", "close"]
        item = _work_item(db, token_id)
        assert item["status"] == TokenWorkStatus.FAILED.value
        with db.engine.connect() as conn:
            followers = (
                conn.execute(
                    select(run_workers_table.c.status).where(
                        run_workers_table.c.run_id == run_id,
                        run_workers_table.c.role == "follower",
                    )
                )
                .scalars()
                .all()
            )
        assert followers == ["departed"]
    finally:
        db.close()
