"""Run the public coordinator through failures at the terminal commit and cleanup boundaries."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.errors import AuditIntegrityError, GracefulShutdownError
from elspeth.contracts.run_result import RunResult
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.run_lifecycle_repository import RunLifecycleRepository
from elspeth.core.landscape.schema import run_coordination_table, runs_table
from elspeth.engine.orchestrator import Orchestrator, PipelineConfig
from elspeth.engine.orchestrator.heartbeat import RunHeartbeatThread
from elspeth.engine.orchestrator.run_state import _RunFailedWithPartialResultError
from tests.fixtures.base_classes import as_sink, as_source
from tests.fixtures.pipeline import build_linear_pipeline
from tests.fixtures.stores import MockPayloadStore


def _run(orch: Orchestrator, **guards) -> None:
    source, _, sinks, graph = build_linear_pipeline([{"value": 1}])
    config = PipelineConfig(sources={"primary": as_source(source)}, transforms=[], sinks={"default": as_sink(sinks["default"])})
    orch.run(config, graph=graph, payload_store=MockPayloadStore(), run_id="terminal-test", **guards)


def _state(db: LandscapeDB) -> tuple[str, bool]:
    with db.engine.connect() as connection:
        status = connection.execute(select(runs_table.c.status)).scalar_one()
        leader = connection.execute(select(run_coordination_table.c.leader_worker_id)).scalar_one()
    return status, leader is not None


@pytest.mark.parametrize("committed", [False, True])
def test_interrupt_at_success_commit_uses_durable_status(committed: bool) -> None:
    original = RunLifecycleRepository.finalize_run
    interrupt = KeyboardInterrupt("finalize interrupted")

    def interrupt_finalize(self, status: RunStatus, *, coordination_token: CoordinationToken):
        if status is RunStatus.COMPLETED:
            if committed:
                original(self, status, coordination_token=coordination_token)
            raise interrupt
        return original(self, status, coordination_token=coordination_token)

    with LandscapeDB.in_memory() as db, patch.object(RunLifecycleRepository, "finalize_run", interrupt_finalize):
        with pytest.raises(KeyboardInterrupt) as raised:
            _run(Orchestrator(db))
        assert raised.value is interrupt
        assert _state(db) == (("completed" if committed else "failed"), False)


@pytest.mark.parametrize("interrupted", [False, True])
def test_summary_failure_releases_finalized_seat(interrupted: bool) -> None:
    primary = GracefulShutdownError(0, "terminal-test") if interrupted else RuntimeError("processing failed")
    with LandscapeDB.in_memory() as db:
        orch = Orchestrator(db)
        with (
            patch.object(orch, "_execute_run", side_effect=primary),
            patch.object(orch._ceremony, "emit_run_summary", side_effect=ValueError("summary failed")),
            pytest.raises(type(primary)) as raised,
        ):
            _run(orch)
        assert raised.value is primary
        assert _state(db) == (("interrupted" if interrupted else "failed"), False)


def test_completed_summary_failure_does_not_repeat_release_or_summary() -> None:
    with LandscapeDB.in_memory() as db:
        orch = Orchestrator(db)
        with (
            patch.object(orch._ceremony, "emit_run_summary", side_effect=ValueError("summary failed")) as summary,
            pytest.raises(ValueError, match="summary failed"),
        ):
            _run(orch)
        assert summary.call_count == 1
        assert _state(db) == ("completed", False)


def test_heartbeat_stop_timeout_preserves_integrity_error_flushes_and_retains_seat() -> None:
    primary = AuditIntegrityError("run failure")
    stop = RunHeartbeatThread.stop

    def stop_timeout(self):
        stop(self)
        raise TimeoutError("heartbeat failed to stop")

    with LandscapeDB.in_memory() as db:
        orch = Orchestrator(db)
        with (
            patch.object(RunHeartbeatThread, "stop", autospec=True, side_effect=stop_timeout) as attempted,
            patch.object(orch, "_execute_run", side_effect=primary),
            patch.object(orch._ceremony, "safe_flush_telemetry", wraps=orch._ceremony.safe_flush_telemetry) as flush,
            pytest.raises(AuditIntegrityError) as raised,
        ):
            _run(orch)
        assert raised.value is primary
        assert attempted.call_count == 1
        flush.assert_called_once()
        assert _state(db)[1]


@pytest.mark.parametrize("guard", ["pre_effect_guard", "check_coordination_latch"])
def test_release_error_preserves_authority_refusal(guard: str) -> None:
    # Not Ctrl-C, which is a stop of the start and gets its own signal.
    primary = SystemExit("caller lost ownership")
    with LandscapeDB.in_memory() as db:

        def lose_authority() -> None:
            with db.engine.connect() as connection:
                if connection.execute(select(runs_table.c.status)).first() is not None:
                    raise primary

        with (
            patch.object(RunCoordinationRepository, "release_seat", side_effect=RuntimeError("release failed")) as release,
            pytest.raises(SystemExit) as raised,
        ):
            _run(Orchestrator(db), **{guard: lose_authority})
        assert raised.value is primary
        release.assert_called_once()
        assert _state(db) == ("running", True)


def test_fresh_partial_failure_keeps_original_cause_and_context() -> None:
    cause = KeyError("source unavailable")
    primary = RuntimeError("processing failed")
    try:
        raise cause
    except KeyError:
        try:
            raise primary from cause
        except RuntimeError:
            wrapper = _RunFailedWithPartialResultError(primary, RunResult("terminal-test", RunStatus.FAILED, 1, 0, 1, 0, 0))
    with LandscapeDB.in_memory() as db:
        orch = Orchestrator(db)
        with patch.object(orch, "_execute_run", side_effect=wrapper), pytest.raises(RuntimeError) as raised:
            _run(orch)
        assert raised.value is primary
        assert primary.__cause__ is cause
        assert primary.__context__ is cause


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("fault", ["heartbeat-integrity", "processing-integrity", "cleanup-integrity", "stop-interrupt"])
def test_competing_exit_failures_preserve_integrity_and_stop_the_heartbeat(resumed: bool, fault: str) -> None:
    from elspeth.engine.orchestrator.authority_guard import CallerAuthorityGuard
    from elspeth.engine.orchestrator.types import ExecutionCounters
    from tests.unit.engine.orchestrator.test_resume_bound_group_backstop import _EarlyCompletionResume

    audit = AuditIntegrityError("integrity failure")
    ordinary = RuntimeError("ordinary failure")
    interrupt = KeyboardInterrupt("stop interrupted before signal")
    stop_count = 0
    original_stop = RunHeartbeatThread.stop
    stopped = []

    def stop(beat):
        nonlocal stop_count
        stop_count += 1
        if fault == "stop-interrupt" and stop_count == 1:
            raise interrupt
        original_stop(beat)
        stopped.append(beat)
        if fault in {"heartbeat-integrity", "processing-integrity"}:
            beat._capture_fatal(audit if fault == "heartbeat-integrity" else ordinary)

    original_check = CallerAuthorityGuard.check
    inside_check = False

    def guard() -> None:
        if inside_check and fault == "cleanup-integrity":
            raise ordinary

    def check(authority):
        nonlocal inside_check
        inside_check = True
        try:
            original_check(authority)
        except RuntimeError as refusal:
            # A plugin's mandatory teardown surfaces a Tier-1 error after
            # observing the caller's loss of authority.
            raise audit from refusal
        finally:
            inside_check = False

    def processing(*args, **kwargs):
        if fault == "processing-integrity":
            raise audit
        if fault == "heartbeat-integrity":
            raise ordinary

    with (
        patch.object(RunHeartbeatThread, "stop", stop),
        patch.object(CallerAuthorityGuard, "check", check),
    ):
        expected = interrupt if fault == "stop-interrupt" else audit
        if resumed:
            harness = _EarlyCompletionResume("exit-failures")
            try:
                with pytest.raises(type(expected)) as raised:
                    harness.drive(
                        backstop=processing, derive=lambda *_: (RunStatus.EMPTY, ExecutionCounters()), check_coordination_latch=guard
                    )
                harness.factory.run_coordination.release_seat.assert_called_once()
                if fault == "cleanup-integrity":
                    harness.factory.run_lifecycle.finalize_run.assert_not_called()
            finally:
                harness.db.close()
        else:
            with LandscapeDB.in_memory() as db:
                orch = Orchestrator(db)
                with (
                    patch("elspeth.engine.orchestrator.run_lifecycle.assert_bound_groups_settled_from_audit", side_effect=processing),
                    pytest.raises(type(expected)) as raised,
                ):
                    _run(orch, check_coordination_latch=guard)
                assert _state(db)[1] is False
                if fault == "cleanup-integrity":
                    assert _state(db)[0] == "running"
        assert raised.value is expected
        assert len(stopped) == 1
        assert stop_count == (2 if fault == "stop-interrupt" else 1)


@pytest.mark.parametrize("committed", [False, True])
def test_resume_interrupt_at_success_commit_keeps_terminal_outcome(committed: bool) -> None:
    from elspeth.engine.orchestrator.types import ExecutionCounters
    from tests.unit.engine.orchestrator.test_resume_bound_group_backstop import _EarlyCompletionResume

    harness = _EarlyCompletionResume("resume-commit-interrupt")
    interrupt = KeyboardInterrupt("readback interrupted")
    record = harness.factory.run_lifecycle.get_run.return_value
    record.status = RunStatus.RUNNING

    def finish(status, *, coordination_token):
        if status is RunStatus.EMPTY:
            if committed:
                record.status = status
            raise interrupt
        record.status = status

    harness.factory.run_lifecycle.finalize_run.side_effect = finish
    try:
        with pytest.raises(KeyboardInterrupt) as raised:
            harness.drive(backstop=lambda *_: None, derive=lambda *_: (RunStatus.EMPTY, ExecutionCounters()))
        assert raised.value is interrupt
        assert record.status is (RunStatus.EMPTY if committed else RunStatus.FAILED)
        stamps = [call.args[0] for call in harness.factory.run_lifecycle.finalize_run.call_args_list]
        assert stamps == ([RunStatus.EMPTY] if committed else [RunStatus.EMPTY, RunStatus.FAILED])
        harness.factory.run_coordination.release_seat.assert_called_once()
    finally:
        harness.db.close()


def test_partial_summary_failure_releases_already_completed_run() -> None:
    primary = RuntimeError("checkpoint deletion failed")
    with LandscapeDB.in_memory() as db:
        orch = Orchestrator(db)
        with (
            patch.object(orch._checkpoints, "delete_checkpoints", side_effect=primary),
            patch.object(orch._ceremony, "emit_partial_summary", side_effect=ValueError("partial summary failed")) as summary,
            pytest.raises(RuntimeError) as raised,
        ):
            _run(orch)
        assert raised.value is primary
        summary.assert_called_once()
        assert _state(db) == ("completed", False)
