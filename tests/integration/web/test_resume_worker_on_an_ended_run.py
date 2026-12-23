"""A resume worker that meets a run whose audit record has already ended must not hold its session.

Through the real routes, execution service, engine, session store and run
recovery. A real run ends in the audit store; the run thread's own terminal
write to the session store is held past its wait (as in
``test_execute_terminal_write_held``), so the session store still says
``running``. A real ``recover_run`` then submits a real resume worker with a
real lease.

The one seam: the direct ``recover_run`` call stands for a recovery pass that
observed the run RUNNING just before the run ended. The window between that
observation and the worker's first resume gate is not reproduced here (a real
web run cannot be left RUNNING without a leader inside one process); it is a
named limit of this test.

What a real run leaves before the worker starts, per case:
- completed / empty / completed with failures (one input row the source
  schema rejects, quarantined to a second output): the success path finalizes the audit run and deletes the
  run's checkpoints before releasing its seat, so the worker meets no
  checkpoint;
- failed: the engine records the run's failure itself when a held progress
  write is given up, mid-read.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch
from uuid import UUID

import pytest
import structlog
from sqlalchemy import func, select

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.checkpoint import CheckpointManager
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import checkpoints_table, run_start_admissions_table
from elspeth.core.landscape.schema import runs_table as audit_runs
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_store import FilesystemPayloadStore
from elspeth.core.retention.purge import PurgeManager
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.service import close_execute_lease_before_transfer
from elspeth.web.sessions.models import runs_table, session_operation_fences_table
from elspeth.web.sessions.protocol import CompositionStateData
from tests.integration.web import test_execute_terminal_write_held as held
from tests.integration.web.test_execute_terminal_write_held import (
    _bounded,
    _HeldRun,
    _recover_until_settled,
    _run_with_a_held_write,
)

_Case = Literal["completed", "empty", "completed_with_failures", "failed"]


def _empty_input(tmp_path: Path) -> Path:
    path = tmp_path / "header_only.csv"
    path.write_text("id,name,value\n")
    return path


def _input_with_one_invalid_row(tmp_path: Path) -> Path:
    """Two rows the source schema accepts and one it rejects (``value`` is not an int)."""
    path = tmp_path / "one_invalid_row.csv"
    path.write_text("id,name,value\n1,alpha,100\n2,beta,not-a-number\n3,gamma,300\n")
    return path


def _quarantine_invalid_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The user's composition quarantines rows its source rejects to a second CSV output.

    The held-write harness composes a source that discards them, which ends
    the run ``completed``. Only the composition the harness saves changes; the
    run, its routes and the engine are the real ones.
    """
    real_save = held._save_composition_state_with_compose_authority

    async def save(session_service: Any, session_id: UUID, data: CompositionStateData, **kwargs: Any) -> Any:
        assert data.sources is not None and data.outputs is not None
        ((source_name, source),) = data.sources.items()
        (primary,) = data.outputs
        quarantine = {
            **primary,
            "name": "quarantine",
            "options": {
                **primary["options"],
                "path": str(Path(primary["options"]["path"]).with_name("quarantine.csv")),
                "schema": {"mode": "observed"},
            },
        }
        composed = replace(data, sources={source_name: {**source, "on_validation_failure": "quarantine"}}, outputs=(primary, quarantine))
        return await real_save(session_service, session_id, composed, **kwargs)

    monkeypatch.setattr(held, "_save_composition_state_with_compose_authority", save)


def _saga(run: _HeldRun) -> dict[str, Any]:
    with run.session_engine.connect() as connection:
        row = connection.execute(
            select(runs_table.c.status, runs_table.c.saga_state, runs_table.c.recovery_required_reason).where(runs_table.c.id == run.run_id)
        ).one()
    return {"status": row.status, "saga_state": row.saga_state, "recovery_required_reason": row.recovery_required_reason}


def _audit_facts(run: _HeldRun) -> dict[str, Any]:
    with LandscapeDB.from_url(str(run.settings.landscape_url), create_tables=False) as db, db.engine.connect() as connection:
        checkpoints = connection.execute(
            select(func.count()).select_from(checkpoints_table).where(checkpoints_table.c.run_id == run.run_id)
        ).scalar_one()
        admission = connection.execute(
            select(run_start_admissions_table.c.state).where(run_start_admissions_table.c.run_id == run.run_id)
        ).scalar_one_or_none()
    return {"audit status": run.audit_status(), "checkpoints": checkpoints, "admission": admission}


def _fence_released(run: _HeldRun) -> bool:
    fences = session_operation_fences_table
    with run.session_engine.connect() as connection:
        released = connection.execute(select(fences.c.released_at).where(fences.c.session_id == run.session_id)).scalar_one()
    return released is not None


async def _submit_resume_worker(run: _HeldRun) -> bool:
    """What a recovery pass does for a run it observed RUNNING: admit, acquire, then ``recover_run``.

    The acquisition is the pass's own (``RunRecoveryCoordinator._recover_candidate``),
    with a real lease and a real lease-release obligation. Returns whether the
    lease was transferred to a worker.
    """
    sessions = run.app.state.session_service
    execution = run.app.state.execution_service
    obligation = execution.execution_lease_release_registry.admit(
        sessions.session_operation_authority,
        session_id=UUID(run.session_id),
        owner_instance_id=sessions.session_operation_owner_instance_id,
        lease_seconds=sessions.session_operation_lease_seconds,
    )
    lease = await SessionOperationLease.acquire(
        sessions.session_operation_authority,
        session_id=UUID(run.session_id),
        operation_kind=SessionOperationKind.EXECUTE,
        owner_instance_id=sessions.session_operation_owner_instance_id,
        lease_seconds=sessions.session_operation_lease_seconds,
        execution_obligation=obligation,
    )
    transferred = False
    try:
        obligation.assert_business_dispatch(lease.context)
        record = await sessions.get_run(UUID(run.run_id))
        transferred = await execution.recover_run(record, lease, resume_existing=True)
        return transferred
    finally:
        if not transferred and not obligation.completion_required:
            await close_execute_lease_before_transfer(lease)


def _output(run: _HeldRun) -> bytes | None:
    """The run's published output file, or None when it published none."""
    return run.output_file.read_bytes() if run.output_file.exists() else None


async def _ended_run(run: _HeldRun) -> None:
    """Wait until the run thread has given up its held write, left the run and handed back its lease."""
    await run.until(run.thread_has_left_the_run)
    await run.until(run.cancelled.is_set)
    await run.until(lambda: _fence_released(run))


async def _scenario(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: _Case) -> None:
    purged: list[int] = []
    real_delete = CheckpointManager.delete_checkpoints

    def counted_delete(manager: CheckpointManager, **kwargs: Any) -> int:
        deleted = real_delete(manager, **kwargs)
        purged.append(deleted)
        return deleted

    monkeypatch.setattr(CheckpointManager, "delete_checkpoints", counted_delete)
    if case == "empty":
        monkeypatch.setattr(held, "TEST_CSV", _empty_input(tmp_path))
    elif case == "completed_with_failures":
        monkeypatch.setattr(held, "TEST_CSV", _input_with_one_invalid_row(tmp_path))
        _quarantine_invalid_rows(monkeypatch)
    hold: Literal["terminal status", "progress event"] = "progress event" if case == "failed" else "terminal status"
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold=hold, give_up_seconds=0.2) as run:
            await _ended_run(run)
            before = {"sessions": _saga(run), **_audit_facts(run), "purged by the success path": purged}
            output_when_ended = _output(run)
            finalisations_when_ended = list(run.output_finalisations)

            transferred = await _submit_resume_worker(run)
            # The worker's lease is handed back when its submission completes, whatever it returned.
            await run.until(lambda: _fence_released(run))
            await run.until(run.thread_has_left_the_run)
            after_worker = {"sessions": _saga(run), **_audit_facts(run)}
            output_after_worker = _output(run)
            finalisations_after_worker = list(run.output_finalisations)
            deferrals = [entry["refusal_cause"] for entry in logs if entry["event"] == "run_worker_refusal_deferred_to_recovery"]

            await _recover_until_settled(run)
            final = await run.status()
            output_after_recovery = _output(run)
            again = await run.client.post(f"/api/sessions/{run.session_id}/execute", headers=run.headers)

    expected_audit = {"completed": "completed", "empty": "empty", "completed_with_failures": "completed_with_failures", "failed": "failed"}[
        case
    ]
    print({"case": case, "before": before, "after worker": after_worker, "deferrals": deferrals, "final": final["status"]})
    assert before["sessions"] == {"status": "running", "saga_state": "running", "recovery_required_reason": None}, before
    assert before["audit status"] == expected_audit, before
    if case != "failed":
        # The real success path deleted the checkpoints it had written; the worker meets none.
        assert before["checkpoints"] == 0 and sum(purged) > 0, before
    # The worker writes nothing: the run stays a recovery candidate.
    assert after_worker["sessions"] == before["sessions"], after_worker
    # A resume worker took the lease, and the one deferral is the worker's own:
    # the engine's check that the run has ended, or the worker's check of the
    # sources, not one of recover_run's sites (which log the same event).
    assert transferred is True
    expected_cause = {
        "completed": "run_terminal",
        "empty": "run_terminal",
        "completed_with_failures": "run_terminal",
        "failed": "incomplete_source",
    }[case]
    assert deferrals == [expected_cause], deferrals
    # The recovery pass reconciles the run to its own recorded outcome.
    assert final["status"] == expected_audit, final.get("error")
    # Output disposition: what the run published when it ended is left as it was.
    # A completed run published its rows (a partly failed one, its valid rows);
    # an empty run has no rows to publish, and a run that failed mid-read published none.
    published = {"completed": True, "empty": False, "completed_with_failures": True, "failed": False}[case]
    assert (output_when_ended is not None) == published, output_when_ended
    assert output_after_worker == output_when_ended
    assert output_after_recovery == output_when_ended
    # The worker started no output finalisation of its own.
    assert finalisations_after_worker == finalisations_when_ended, finalisations_after_worker
    # The session is free again: a new run is accepted.
    assert again.status_code == 202, again.text


@pytest.mark.integration
@_bounded
async def test_a_resume_worker_leaves_a_completed_run_to_recovery_and_frees_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scenario(tmp_path, monkeypatch, "completed")


@pytest.mark.integration
@_bounded
async def test_a_resume_worker_leaves_an_empty_run_to_recovery_and_frees_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scenario(tmp_path, monkeypatch, "empty")


@pytest.mark.integration
@_bounded
async def test_a_resume_worker_leaves_a_partly_failed_run_to_recovery_and_frees_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scenario(tmp_path, monkeypatch, "completed_with_failures")


@pytest.mark.integration
@_bounded
async def test_a_resume_worker_leaves_a_failed_run_to_recovery_and_frees_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _scenario(tmp_path, monkeypatch, "failed")


@pytest.mark.integration
@pytest.mark.parametrize("purge", [False, True], ids=["intact", "purged"])
@_bounded
async def test_resume_worker_after_failed_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, purge: bool) -> None:
    """An exhausted source makes this failure resumable until its payloads are retired.

    Submit the same stale recovery decision as the other ended-run cases.
    Only the intact worker may hydrate the snapshot and publish output.
    """
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    target = ActivationTarget(control / "record", "web", 1)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    async with _run_with_a_held_write(
        data, monkeypatch, hold="progress event", give_up_seconds=0.2, deployment=target, snapshot_for_resume=True
    ) as run:
        await _ended_run(run)
        assert run.audit_status() == "failed"
        assert run.stored_status() == "running"
        assert _audit_facts(run)["checkpoints"] > 0
        assert _output(run) is None
        with LandscapeDB.from_url(run.settings.get_landscape_url(), create_tables=False) as db:
            header = select(audit_runs).where(audit_runs.c.run_id == run.run_id)
            with db.write_connection() as conn:
                finished = read_landscape_decision_time(conn) - timedelta(days=100)
                conn.execute(
                    audit_runs.update()
                    .where(audit_runs.c.run_id == run.run_id)
                    .values(started_at=finished - timedelta(seconds=1), completed_at=finished)
                )
                assert conn.execute(header).one().payloads_purged_at is None
            if purge:
                binding = require_ready_payload_root(db, run.settings.get_payload_store_path())
                manager = PurgeManager(db, FilesystemPayloadStore.open_existing(binding))
                result = manager.purge_payloads(target=target, retention_days=90, actor_id="operator")
                assert result.complete and result.physical_removals > 0, result
            with db.read_only_connection() as conn:
                before = conn.execute(header).one()
                assert (before.payloads_purged_at is not None) is purge
            with structlog.testing.capture_logs() as logs, patch.object(files, "read_held", wraps=files.read_held) as reads:
                assert await _submit_resume_worker(run)
                await run.until(lambda: _fence_released(run))
                await run.until(run.thread_has_left_the_run)
                deferrals = [
                    (entry["run_id"], entry["refusal_kind"], entry["refusal_cause"])
                    for entry in logs
                    if entry["event"] == "run_worker_refusal_deferred_to_recovery"
                ]
                if purge:
                    assert deferrals == [(run.run_id, "engine", "payloads_purged")]
                    assert run.stored_status() == "running"
                    with db.read_only_connection() as conn:
                        assert conn.execute(header).one() == before
                    await _recover_until_settled(run)
                    reads.assert_not_called()
                    assert _output(run) is None
                    with db.read_only_connection() as conn:
                        assert conn.execute(header).one() == before
                else:
                    assert not deferrals
                    assert reads.called
                    assert _output(run) is not None
            expected = "failed" if purge else "completed"
            assert run.audit_status() == run.stored_status() == (await run.status())["status"] == expected
            assert run.stored_terminal_events() == [expected]
