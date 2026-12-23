"""A recovery pass that loses a run's session lease leaves that run to the next pass; the recovery task goes on."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update
from structlog.testing import capture_logs

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.engine.orchestrator.abandon import abandon_leaderless_run
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.sessions.models import session_operation_fences_table
from tests.helpers.recovered_run_app import ended, kill_before_the_first_effect, pass_often, recovery_app


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["first", "early", "periodic"])
async def test_a_pass_whose_lease_is_lost_during_a_step_leaves_the_run_to_the_next_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The renewal finds the lease ended while the step is at work in its thread."""
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)
    app = recovery_app(tmp_path)
    with LandscapeDB.from_url(app.state.settings.get_landscape_url(), create_tables=False) as db:
        abandon_leaderless_run(db, str(run.id), payload_binding=require_ready_payload_root(db, app.state.settings.get_payload_store_path()))
    # Renewed every second instead of every ten.
    monkeypatch.setattr(app.state.session_service, "_session_operation_lease_seconds", 3)
    one_pass, step = RunRecoveryCoordinator.recover, RunRecoveryCoordinator._reconcile_resumable_terminal
    kinds: list[str] = []
    lost_in: list[str] = []

    async def recover(self: RunRecoveryCoordinator, *, early: bool = False) -> frozenset[str]:
        kinds.append("first" if not kinds else "early" if early else "periodic")
        if not lost_in and kinds[-1] != kind:
            return frozenset()
        return await one_pass(self, early=early)

    def loses_its_lease(self: RunRecoveryCoordinator, run: Any, status: Any, lease: SessionOperationLease, *args: Any) -> bool:
        if not lost_in:
            lost_in.append(kinds[-1])
            with app.state.session_engine.begin() as conn:
                conn.execute(update(session_operation_fences_table).values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC)))
            until = time.monotonic() + 60
            while lease.renewal_error is None:
                assert time.monotonic() < until
                time.sleep(0.02)
        return step(self, run, status, lease, *args)

    monkeypatch.setattr(RunRecoveryCoordinator, "recover", recover)
    monkeypatch.setattr(RunRecoveryCoordinator, "_reconcile_resumable_terminal", loses_its_lease)
    pass_often(monkeypatch)
    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            if kind == "early":
                app.state.execution_service._early_recovery_passes.request(str(run.id))
            final = await ended(app, run)
            async with asyncio.timeout(60):
                while not any(entry["event"] == "run_recovery_candidate_no_longer_fails" for entry in logs):
                    await asyncio.sleep(0.02)
            assert not app.state.instance_draining.is_set()
    assert (lost_in, final.status) == ([kind], "cancelled")
    assert [
        (entry["event"], entry["run_id"], entry["error_type"]) for entry in logs if entry["event"].startswith("run_recovery_candidate")
    ] == [
        ("run_recovery_candidate_failed", str(run.id), "SessionOperationFenceLost"),
        ("run_recovery_candidate_no_longer_fails", str(run.id), "SessionOperationFenceLost"),
    ]


@pytest.mark.asyncio
async def test_a_recovery_task_that_ends_cancelled_stops_a_server_that_is_not_stopping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = recovery_app(tmp_path)
    one_pass = RunRecoveryCoordinator.recover
    passes: list[None] = []

    async def recover(self: RunRecoveryCoordinator, *, early: bool = False) -> frozenset[str]:
        passes.append(None)
        if len(passes) > 1:
            raise asyncio.CancelledError
        return await one_pass(self, early=early)

    monkeypatch.setattr(RunRecoveryCoordinator, "recover", recover)
    pass_often(monkeypatch)
    with capture_logs() as logs:
        async with app.router.lifespan_context(app), asyncio.timeout(60):
            while not app.state.instance_draining.is_set():
                await asyncio.sleep(0.02)
    assert [entry["log_level"] for entry in logs if entry["event"] == "recovery_task_cancelled"] == ["error"]


@pytest.mark.asyncio
async def test_an_ordinary_stop_of_the_server_ends_the_recovery_task_without_an_alert(tmp_path: Path) -> None:
    app = recovery_app(tmp_path)
    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            assert not app.state.instance_draining.is_set()
    assert not [entry for entry in logs if entry["event"] == "recovery_task_cancelled"]
