"""Process-death proofs through the real PostgreSQL recovery coordinator."""

from __future__ import annotations

import asyncio
import hashlib
import multiprocessing
import os
import signal
import sys
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
import structlog
from psycopg import sql
from sqlalchemy import select
from sqlalchemy.engine import make_url
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.fixtures.landscape import leader_coordination_token, register_test_node
from tests.helpers.execution_custody import ExecutionTestCustody
from tests.helpers.process_diagnostics import ProcessDiagnostics, trace_child_process
from tests.helpers.secret_audit import scoped_secret_service_without_secrets
from tests.testcontainer.web.test_cross_process_run_control_postgres import _envelope
from tests.testcontainer.web.test_global_run_recovery_postgres import _expire_fence, _expire_instance, _register_live_instance
from tests.unit.web.blobs.test_service_fencing import _reserve_output_blob
from tests.unit.web.test_app import _settings

from elspeth.contracts.audit import TokenRef
from elspeth.contracts.chargeable_admission import ChargeableAdmissionPolicy
from elspeth.contracts.coordination import mint_worker_id
from elspeth.contracts.declaration_contracts import freeze_declaration_registry
from elspeth.contracts.enums import NodeType, RunStatus, TerminalOutcome, TerminalPath
from elspeth.contracts.tier_registry import freeze_tier_registry
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory
from elspeth.core.landscape.schema import run_coordination_table, run_workers_table
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer import yaml_generator
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.execution.progress import ProgressBroadcaster
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.secrets.wiring_policy import EMPTY_SECRET_WIRING_POLICY
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import blobs_table, run_events_table, runs_table
from elspeth.web.sessions.protocol import CompositionStateData
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.service import SessionServiceImpl
from elspeth.web.sessions.telemetry import build_sessions_telemetry

pytestmark = pytest.mark.testcontainer
_OUTPUT = b"value\n"
_NO_QUOTA_POLICY = ChargeableAdmissionPolicy(
    identity_token_quota_configured=False,
    container_token_quota_configured=False,
    secret_wiring_hash=EMPTY_SECRET_WIRING_POLICY.canonical_hash,
)


@pytest.fixture
def recovery_databases(external_deployment_postgres_url):
    base = make_url(external_deployment_postgres_url).set(drivername="postgresql")
    names = (f"reconcile_sessions_{uuid4().hex}", f"reconcile_landscape_{uuid4().hex}")
    with psycopg.connect(base.render_as_string(hide_password=False), autocommit=True) as admin:
        for name in names:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield tuple(base.set(drivername="postgresql+psycopg", database=name).render_as_string(hide_password=False) for name in names)
    finally:
        with psycopg.connect(base.render_as_string(hide_password=False), autocommit=True) as admin:
            for name in names:
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def _service(engine, owner):
    _register_live_instance(engine, owner)
    return SessionServiceImpl(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test.process-reconciliation"),
        owner_instance_id=owner,
    )


def _die_after_engine_result(session_url, landscape_url, data_dir, terminal, connection):
    async def seed():
        engine = create_session_engine(session_url)
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="alice")
            grant_test_pipeline_user(conn, identity_id="alice")
        owner = f"crashed-admitter-{uuid4()}"
        sessions = _service(engine, owner)
        session = await sessions.create_session("alice", "crash handoff", "local")
        authority = sessions.session_operation_authority
        compose = authority.acquire(
            session_id=session.id, operation_kind=SessionOperationKind.COMPOSE, owner_instance_id=owner, lease_seconds=300
        )
        state = await sessions.save_composition_state(
            session.id,
            CompositionStateData(is_valid=True),
            provenance="session_seed",
            session_operation_context=compose,
        )
        authority.release(compose)
        execute = authority.acquire(
            session_id=session.id, operation_kind=SessionOperationKind.EXECUTE, owner_instance_id=owner, lease_seconds=300
        )
        run = await sessions.create_run(session.id, state.id, session_operation_context=execute, execution_input=_envelope())
        authority.mutate(execute, lambda tx: tx.runs.issue_start_permit(run_id=run.id, policy=_NO_QUOTA_POLICY))
        blobs = BlobServiceImpl(engine, Path(data_dir))
        blob = _reserve_output_blob(blobs, execute, run.id)
        Path(blob.storage_path).write_bytes(_OUTPUT)
        await sessions.update_run_status(run.id, "running", landscape_run_id=str(run.id), session_operation_context=execute)
        freeze_declaration_registry()
        freeze_tier_registry()
        with LandscapeDB.from_url(landscape_url) as db:
            if terminal == "sealed_failure":
                from unittest.mock import patch

                from tests.fixtures.base_classes import as_sink, as_source
                from tests.fixtures.pipeline import build_production_graph
                from tests.fixtures.plugins import CollectSink

                from elspeth.contracts.config.runtime import RuntimeCheckpointConfig
                from elspeth.contracts.errors import FrameworkBugError
                from elspeth.core.checkpoint import CheckpointManager
                from elspeth.core.config import CheckpointSettings
                from elspeth.core.payload_store import FilesystemPayloadStore
                from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
                from elspeth.engine.processor import RowProcessor
                from elspeth.plugins.sources.json_source import JSONSource

                path = Path(data_dir) / "input.jsonl"
                path.write_text('{"value":1}\n{"value":2}\n')
                source = JSONSource(
                    {"path": str(path), "schema": {"mode": "observed"}, "on_validation_failure": "discard", "snapshot_for_resume": True}
                )
                config = PipelineConfig(
                    sources={"primary": as_source(source)},
                    transforms=[],
                    sinks={"output": as_sink(CollectSink("output"))},
                    sink_effect_modes={"output": "write"},
                )
                runner = Orchestrator(
                    db=db,
                    checkpoint_manager=CheckpointManager(db),
                    checkpoint_config=RuntimeCheckpointConfig.from_settings(CheckpointSettings(enabled=True, frequency="every_row")),
                )
                store = FilesystemPayloadStore(_settings(Path(data_dir)).get_payload_store_path())

                def die_before_stamp(*args, **kwargs):
                    connection.send((str(run.id), str(session.id), owner, str(blob.id), blob.storage_path))
                    os.kill(os.getpid(), signal.SIGKILL)

                with (
                    patch("elspeth.engine.processor.run_boundary_checks", side_effect=FrameworkBugError("delivery fault")),
                    patch.object(RowProcessor, "_emit_token_completed", die_before_stamp),
                ):
                    runner.run(
                        config,
                        graph=build_production_graph(config),
                        payload_store=store,
                        run_id=str(run.id),
                        openrouter_catalog_sha256="a" * 64,
                        openrouter_catalog_source="bundled",
                    )
                raise AssertionError("source failure did not reach notification")
            # The Landscape fixture is audit-only. The output under recovery belongs to the Web blob service.
            repositories = RecorderFactory(db)
            repositories.run_lifecycle.begin_run(
                config={},
                canonical_version="v1",
                run_id=str(run.id),
                openrouter_catalog_sha256="0" * 64,
                openrouter_catalog_source="bundled",
            )
            if terminal is True:
                leader = leader_coordination_token(repositories, str(run.id))
                source_id = register_test_node(repositories.data_flow, str(run.id), "source", node_type=NodeType.SOURCE)
                _, token = repositories.data_flow.create_row_with_token(
                    source_id, 0, {"value": 1}, source_row_index=0, ingest_sequence=0, coordination_token=leader
                )
                repositories.data_flow.record_token_outcome_leader(
                    TokenRef(token.token_id, str(run.id)),
                    TerminalOutcome.SUCCESS,
                    TerminalPath.FILTER_DROPPED,
                    coordination_token=leader,
                )
                repositories.run_lifecycle.complete_run(RunStatus.COMPLETED, coordination_token=leader)
            elif terminal:
                leader = leader_coordination_token(repositories, str(run.id))
                if terminal == "interrupted_mid_read":
                    source_id = register_test_node(repositories.data_flow, str(run.id), "source", node_type=NodeType.SOURCE)
                    repositories.run_lifecycle.record_run_source(
                        source_node_id=source_id,
                        source_name="source",
                        plugin_name="test_source",
                        config_hash="0" * 64,
                        # Still reading: a source in ``cut_short`` or ``exhausted`` delivers no more.
                        lifecycle_state="loading",
                        coordination_token=leader,
                    )
                    result_status = RunStatus.INTERRUPTED
                elif terminal == "interrupted":
                    # By an abandon: a run that its owner stopped in order is continued instead.
                    repositories.run_coordination.release_seat(token=leader)
                    leader = repositories.run_coordination.acquire_run_leadership(
                        run_id=str(run.id), worker_id=mint_worker_id(str(run.id)), window_seconds=30, entry_point="abandon"
                    )
                    result_status = RunStatus.INTERRUPTED
                elif terminal == "stopped_in_order":
                    result_status = RunStatus.INTERRUPTED
                else:
                    result_status = RunStatus(terminal)
                repositories.run_lifecycle.complete_run(result_status, coordination_token=leader)
                repositories.run_coordination.release_seat(token=leader)
        connection.send((str(run.id), str(session.id), owner, str(blob.id), blob.storage_path))
        # No lease release, service shutdown or destructor can run at this seam.
        os._exit(73)

    asyncio.run(seed())


def _run_reconciler(session_url, landscape_url, data_dir, crash_before_outputs, connection):
    async def recover():
        execution_fixture = ExecutionTestCustody(asyncio.get_running_loop(), Path(data_dir))
        primary: BaseException | None = None
        try:
            engine = create_session_engine(session_url)
            owner = f"reconciler-{uuid4()}"
            sessions = _service(engine, owner)
            telemetry = build_sessions_telemetry()
            blobs = BlobServiceImpl(engine, Path(data_dir))
            execution = execution_fixture.bind(
                ExecutionServiceImpl.for_trained_operator(
                    loop=asyncio.get_running_loop(),
                    broadcaster=ProgressBroadcaster(asyncio.get_running_loop(), telemetry=telemetry),
                    settings=_settings(Path(data_dir)),
                    session_service=sessions,
                    secret_service=scoped_secret_service_without_secrets(engine),
                    yaml_generator=yaml_generator,
                    telemetry=telemetry,
                    blob_service=blobs,
                    execution_lease_release_registry=execution_fixture.registry(asyncio.get_running_loop()),
                )
            )
            coordinator = RunRecoveryCoordinator(sessions, execution, blobs, landscape_url=landscape_url, create_tables=False)
            if crash_before_outputs == "pause_after_observe":
                from unittest.mock import patch

                from elspeth.web.execution import recovery as recovery_module

                original_observe = recovery_module.observe_run
                paused = False

                def observe_then_pause(*args, **kwargs):
                    nonlocal paused
                    observation = original_observe(*args, **kwargs)
                    if not paused:
                        paused = True
                        connection.send(("observed", observation.status.value))
                        assert connection.recv() == "continue"
                    return observation

                with patch.object(recovery_module, "observe_run", observe_then_pause):
                    await coordinator.recover()
            elif crash_before_outputs:
                from unittest.mock import patch

                async def die_before_outputs(*args, **kwargs):
                    connection.send(("projection_committed", owner))
                    os._exit(74)

                with patch.object(blobs, "finalize_run_output_blobs", die_before_outputs):
                    await coordinator.recover()
                raise AssertionError("expected the process to die at output finalization")
            else:
                await coordinator.recover()
            await coordinator.recover()
            await execution_fixture.shutdown_service(execution)
            engine.dispose()
            connection.send(("recovered", owner))
        except BaseException as original:
            primary = original
            raise
        finally:
            try:
                await execution_fixture.close()
            except BaseException as cleanup:
                if primary is not None and cleanup is not primary:
                    raise BaseExceptionGroup("Child execution and owned cleanup failed", [primary, cleanup]) from None
                raise

    asyncio.run(recover())


def _traced_process_target(target, args, sender, diagnostic_path):
    from tests.helpers.child_executor_lifecycle import child_executor_lifecycle

    with child_executor_lifecycle(), trace_child_process(diagnostic_path) as phase:
        phase(f"running {target.__module__}.{target.__qualname__}")
        target(*args, sender)
        phase("target returned")


class _RecoveryProcessCustodyUnknown(AssertionError):
    """Keep the exact unresolved child and diagnostics rooted; never a RED proof."""

    def __init__(self, process: BaseProcess, diagnostics: ProcessDiagnostics) -> None:
        super().__init__("INCONCLUSIVE: owned recovery subprocess exit was not joined")
        self.process = process
        self.diagnostics = diagnostics


def _close_owned_recovery_process(
    process: BaseProcess,
    connections: tuple[Connection, ...],
    diagnostics: ProcessDiagnostics,
    primary: BaseException | None,
) -> None:
    failures: list[BaseException] = []
    joined = False

    def observe_alive() -> bool | None:
        try:
            return process.is_alive()
        except BaseException as original:
            failures.append(original)
            return None

    def join_and_observe_exit() -> bool:
        try:
            process.join(timeout=10)
        except BaseException as original:
            failures.append(original)
            return False
        alive = observe_alive()
        try:
            exitcode = process.exitcode
        except BaseException as original:
            failures.append(original)
            return False
        # join(timeout) returning alone does not prove the child exited.
        return alive is False and exitcode is not None

    if observe_alive() is not False:
        try:
            process.terminate()
        except BaseException as original:
            failures.append(original)
    joined = join_and_observe_exit()
    if not joined:
        if observe_alive() is not False:
            try:
                process.kill()
            except BaseException as original:
                failures.append(original)
        joined = join_and_observe_exit()
    for connection in connections:
        try:
            connection.close()
        except BaseException as original:
            failures.append(original)
    if joined:
        try:
            process.close()
        except BaseException as original:
            failures.append(original)
        try:
            diagnostics.close()
        except BaseException as original:
            failures.append(original)
    else:
        # Neither a signal nor a missing Process.start return proves absence.
        # Retain this exact owner and diagnostic path for the parent controller.
        failures.append(_RecoveryProcessCustodyUnknown(process, diagnostics))
    if failures:
        roots = ([primary] if primary is not None else []) + failures
        if len(roots) == 1:
            raise roots[0]
        raise BaseExceptionGroup("Recovery body and owned cleanup originals", roots) from None


def _process(target, *args, expected_exit):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    diagnostics = ProcessDiagnostics()
    process = context.Process(target=_traced_process_target, args=(target, args, sender, diagnostics.path))
    try:
        process.start()
        sender.close()
        if not receiver.poll(90):
            raise AssertionError(f"recovery subprocess did not report its durable seam\n{diagnostics.snapshot(process)}")
        try:
            result = receiver.recv()
        except EOFError as exc:
            raise AssertionError(f"recovery subprocess exited before its durable seam\n{diagnostics.snapshot(process)}") from exc
        process.join(timeout=30)
        assert process.exitcode == expected_exit, diagnostics.snapshot(process)
        return result
    finally:
        _close_owned_recovery_process(process, (receiver, sender), diagnostics, sys.exc_info()[1])


def _expire_dead_owner(session_url, session_id, owner):
    engine = create_session_engine(session_url)
    try:
        _expire_fence(engine, UUID(session_id))
        _expire_instance(engine, owner)
    finally:
        engine.dispose()


def _web_snapshot(session_url, run_id, blob_id):
    engine = create_session_engine(session_url)
    try:
        with engine.connect() as conn:
            run = conn.execute(select(runs_table).where(runs_table.c.id == run_id)).one()
            blob = conn.execute(select(blobs_table).where(blobs_table.c.id == blob_id)).one()
            events = conn.execute(select(run_events_table).where(run_events_table.c.run_id == run_id)).all()
            return run, blob, events
    finally:
        engine.dispose()


@pytest.mark.timing_sensitive
def test_recover_sealed_failure_before_stamp(recovery_databases, tmp_path):
    from tests.fixtures.landscape import expire_leader_seat, expire_worker

    from elspeth.core.landscape.schema import run_sources_table, token_outcomes_table

    session_url, landscape_url = recovery_databases
    run_id, session_id, owner, blob_id, _ = _process(
        _die_after_engine_result, session_url, landscape_url, str(tmp_path), "sealed_failure", expected_exit=-signal.SIGKILL
    )
    _expire_dead_owner(session_url, session_id, owner)
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
        assert RecorderFactory(db).run_lifecycle.get_run(run_id).status is RunStatus.RUNNING
        with db.connection() as conn:
            assert conn.execute(select(run_sources_table.c.lifecycle_state)).scalar_one() == "interrupted"
            assert conn.execute(select(token_outcomes_table.c.path)).scalar_one() == "unrouted"
            worker = conn.execute(select(run_workers_table.c.worker_id)).scalar_one()
        expire_worker(db.engine, worker, seconds_ago=3600)
        expire_leader_seat(db, run_id)
    _process(_run_reconciler, session_url, landscape_url, str(tmp_path), False, expected_exit=0)
    run, _, events = _web_snapshot(session_url, run_id, blob_id)
    assert (run.status, run.saga_state, len(events)) == ("cancelled", "terminal", 1)
    assert run.cancellation_source == "reconciler"
    assert run.error == (
        "This run was interrupted while reading its input. Its output is missing or incomplete. Run it again. "
        "No rows were written to the output."
    )
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
        assert RecorderFactory(db).run_lifecycle.get_run(run_id).status is RunStatus.INTERRUPTED


def test_dead_owner_terminal_truth_and_output_finalization_survive_second_process_death(recovery_databases, tmp_path):
    session_url, landscape_url = recovery_databases
    run_id, session_id, owner, blob_id, storage_path = _process(
        _die_after_engine_result,
        session_url,
        landscape_url,
        str(tmp_path),
        True,
        expected_exit=73,
    )
    run, blob, events = _web_snapshot(session_url, run_id, blob_id)
    assert (run.status, blob.status, len(events)) == ("running", "pending", 0)
    _expire_dead_owner(session_url, session_id, owner)
    seam, recovery_owner = _process(_run_reconciler, session_url, landscape_url, str(tmp_path), True, expected_exit=74)
    assert seam == "projection_committed"
    run, blob, events = _web_snapshot(session_url, run_id, blob_id)
    assert (run.status, run.saga_state, blob.status, len(events)) == ("completed", "running", "pending", 1)
    assert events[0].event_type == "completed"
    _expire_dead_owner(session_url, session_id, recovery_owner)
    _process(_run_reconciler, session_url, landscape_url, str(tmp_path), False, expected_exit=0)
    run, blob, events = _web_snapshot(session_url, run_id, blob_id)
    assert (run.status, run.saga_state, blob.status, len(events)) == ("completed", "terminal", "ready", 1)
    assert blob.content_hash == hashlib.sha256(_OUTPUT).hexdigest()
    assert blob.size_bytes == len(_OUTPUT)
    assert Path(storage_path).read_bytes() == _OUTPUT
    assert run.rows_processed == run.rows_succeeded == 1
    assert run.rows_failed == 0
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
        assert RecorderFactory(db).run_lifecycle.get_run(run_id).status == RunStatus.COMPLETED


def test_dead_web_owner_with_live_landscape_seat_defers_without_terminal_projection_or_landscape_mutation(recovery_databases, tmp_path):
    session_url, landscape_url = recovery_databases
    run_id, session_id, owner, blob_id, storage_path = _process(
        _die_after_engine_result,
        session_url,
        landscape_url,
        str(tmp_path),
        False,
        expected_exit=73,
    )
    original_run, original_blob, _ = _web_snapshot(session_url, run_id, blob_id)
    _expire_dead_owner(session_url, session_id, owner)
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db, db.engine.connect() as conn:
        before = tuple(
            conn.execute(select(table).where(table.c.run_id == run_id)).all() for table in (run_coordination_table, run_workers_table)
        )
    _process(_run_reconciler, session_url, landscape_url, str(tmp_path), False, expected_exit=0)
    run, blob, events = _web_snapshot(session_url, run_id, blob_id)
    assert (run.status, blob.status, len(events)) == ("running", "pending", 0)
    assert run.finished_at is None
    assert (run.owner_instance_id, run.owner_epoch) == (original_run.owner_instance_id, original_run.owner_epoch)
    assert (blob.custody_operation_id, blob.custody_operation_epoch) == (
        original_blob.custody_operation_id,
        original_blob.custody_operation_epoch,
    )
    assert Path(storage_path).read_bytes() == _OUTPUT
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
        assert RecorderFactory(db).run_lifecycle.get_run(run_id).status == RunStatus.RUNNING
        with db.engine.connect() as conn:
            after = tuple(
                conn.execute(select(table).where(table.c.run_id == run_id)).all() for table in (run_coordination_table, run_workers_table)
            )
    assert after == before


@pytest.mark.parametrize(
    ("ending", "terminal_status"), [("failed", "failed"), ("interrupted", "interrupted"), ("stopped_in_order", "interrupted")]
)
def test_cli_takeover_after_resumable_snapshot_defers_all_web_projection(recovery_databases, tmp_path, ending, terminal_status):
    session_url, landscape_url = recovery_databases
    run_id, session_id, owner, blob_id, _ = _process(
        _die_after_engine_result,
        session_url,
        landscape_url,
        str(tmp_path),
        ending,
        expected_exit=73,
    )
    _expire_dead_owner(session_url, session_id, owner)
    original_run, original_blob, original_events = _web_snapshot(session_url, run_id, blob_id)
    spawn = multiprocessing.get_context("spawn")
    controller, participant = spawn.Pipe()
    diagnostics = ProcessDiagnostics()
    process = spawn.Process(
        target=_traced_process_target,
        args=(
            _run_reconciler,
            (session_url, landscape_url, str(tmp_path), "pause_after_observe"),
            participant,
            diagnostics.path,
        ),
    )
    try:
        process.start()
        participant.close()
        assert controller.poll(60)
        assert controller.recv() == ("observed", terminal_status)
        with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
            repositories = RecorderFactory(db)
            cli_token = repositories.run_coordination.acquire_run_leadership(
                run_id=run_id,
                worker_id=mint_worker_id(run_id),
                window_seconds=80,
                entry_point="resume",
            )
            with db.engine.connect() as conn:
                before = tuple(
                    conn.execute(select(table).where(table.c.run_id == run_id)).all()
                    for table in (run_coordination_table, run_workers_table)
                )
            controller.send("continue")
            assert controller.poll(60)
            assert controller.recv()[0] == "recovered"
            process.join(timeout=30)
            assert process.exitcode == 0
            run, blob, events = _web_snapshot(session_url, run_id, blob_id)
            assert (run.status, run.owner_instance_id, run.owner_epoch) == (
                original_run.status,
                original_run.owner_instance_id,
                original_run.owner_epoch,
            )
            assert run.finished_at is None
            assert events == original_events == []
            assert (blob.status, blob.custody_operation_id, blob.custody_operation_epoch) == (
                original_blob.status,
                original_blob.custody_operation_id,
                original_blob.custody_operation_epoch,
            )
            with db.engine.connect() as conn:
                after = tuple(
                    conn.execute(select(table).where(table.c.run_id == run_id)).all()
                    for table in (run_coordination_table, run_workers_table)
                )
            assert after == before
            assert repositories.run_lifecycle.get_run(run_id).status == RunStatus.RUNNING
            repositories.run_lifecycle.complete_run(RunStatus.EMPTY, coordination_token=cli_token)
            repositories.run_coordination.release_seat(token=cli_token)
        _process(_run_reconciler, session_url, landscape_url, str(tmp_path), False, expected_exit=0)
        recovered_run, recovered_blob, recovered_events = _web_snapshot(session_url, run_id, blob_id)
        assert (recovered_run.status, recovered_blob.status, len(recovered_events)) == ("empty", "ready", 1)
    finally:
        _close_owned_recovery_process(process, (controller, participant), diagnostics, sys.exc_info()[1])


@pytest.mark.parametrize(
    "terminal_status,web_status,blob_status,expected_error",
    [
        pytest.param("failed", "failed", "error", "Recovered authoritative failed Landscape run", id="failed-failed-error"),
        pytest.param(
            "interrupted",
            "cancelled",
            "pending",
            "This run was interrupted and then ended, and it cannot be continued here; run it again. No rows were written to the output.",
            id="abandoned-cancelled-kept",
        ),
        pytest.param(
            "interrupted_mid_read",
            "cancelled",
            "error",
            "This run was interrupted while reading its input. Its output is missing or incomplete. Run it again. "
            "No rows were written to the output.",
            id="interrupted-mid-read-cancelled-error",
        ),
    ],
)
def test_resumable_terminal_projection_preserves_original_landscape_result(
    recovery_databases, tmp_path, terminal_status, web_status, blob_status, expected_error
):
    session_url, landscape_url = recovery_databases
    run_id, session_id, owner, blob_id, storage_path = _process(
        _die_after_engine_result,
        session_url,
        landscape_url,
        str(tmp_path),
        terminal_status,
        expected_exit=73,
    )
    assert Path(storage_path).read_bytes() == _OUTPUT
    _expire_dead_owner(session_url, session_id, owner)
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
        original = RecorderFactory(db).run_lifecycle.get_run(run_id)
    _process(_run_reconciler, session_url, landscape_url, str(tmp_path), False, expected_exit=0)
    run, blob, events = _web_snapshot(session_url, run_id, blob_id)
    assert (run.status, run.saga_state, blob.status, len(events)) == (web_status, "terminal", blob_status, 1)
    assert run.error == expected_error
    assert events[0].event_type == web_status
    assert blob.content_hash is None
    assert blob.size_bytes == 0
    # An administrator's end of the run leaves its outputs as they were found.
    assert Path(storage_path).exists() is (blob_status == "pending")
    with LandscapeDB.from_url(landscape_url, create_tables=False) as db:
        current = RecorderFactory(db).run_lifecycle.get_run(run_id)
    assert current.status == original.status
    assert current.completed_at == original.completed_at
