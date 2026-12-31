"""Trouble with one statement of a recovery pass's run lease ends nobody: the server serves on, its stop ends, the lease is given back."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from elspeth.web import async_workers
from elspeth.web.coordination.contracts import SessionOperationKind
from elspeth.web.coordination.repository import _SessionOperationAuthorityRepository
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.sessions.models import runs_table, session_operation_fences_table
from tests.helpers.recovered_run_app import kill_before_the_first_effect, pass_often, recovery_app, request

# A stop that takes longer has not ended: without the trouble it takes well under a second.
_STOP_SECONDS = 20.0
# The pass whose lease meets the trouble. The passes before it find the payload folder away and leave the run waiting.
_TROUBLED_PASS = 3

# Arranges the trouble and returns the list that is filled once a lease statement has met it.
_Trouble = Callable[[pytest.MonkeyPatch, FastAPI, Callable[[], bool]], list[None]]


def _no_answer() -> OperationalError:
    return OperationalError("UPDATE session_operation_fences", {}, sqlite3.OperationalError("database is locked"))


def _the_release_gets_no_answer_once(monkeypatch: pytest.MonkeyPatch, app: FastAPI, troubled: Callable[[], bool]) -> list[None]:
    release = _SessionOperationAuthorityRepository.release
    met: list[None] = []

    def unanswered_once(self: _SessionOperationAuthorityRepository, context: Any) -> None:
        if troubled() and not met and context.operation_kind is SessionOperationKind.EXECUTE:
            met.append(None)
            raise _no_answer()
        release(self, context)

    monkeypatch.setattr(_SessionOperationAuthorityRepository, "release", unanswered_once)
    return met


def _the_acquisition_gets_no_answer_once(monkeypatch: pytest.MonkeyPatch, app: FastAPI, troubled: Callable[[], bool]) -> list[None]:
    acquire = _SessionOperationAuthorityRepository.acquire_identified
    met: list[None] = []

    def unanswered_once(self: _SessionOperationAuthorityRepository, **named: Any) -> Any:
        if troubled() and not met and named["operation_kind"] is SessionOperationKind.EXECUTE:
            met.append(None)
            raise _no_answer()
        return acquire(self, **named)

    monkeypatch.setattr(_SessionOperationAuthorityRepository, "acquire_identified", unanswered_once)
    return met


def _the_lease_has_run_out_at_its_release(monkeypatch: pytest.MonkeyPatch, app: FastAPI, troubled: Callable[[], bool]) -> list[None]:
    release = _SessionOperationAuthorityRepository.release
    met: list[None] = []

    def after_the_end(self: _SessionOperationAuthorityRepository, context: Any) -> None:
        if troubled() and not met and context.operation_kind is SessionOperationKind.EXECUTE:
            met.append(None)
            with app.state.session_engine.begin() as conn:
                conn.execute(update(session_operation_fences_table).values(lease_expires_at=datetime(2000, 1, 1, tzinfo=UTC)))
        release(self, context)

    monkeypatch.setattr(_SessionOperationAuthorityRepository, "release", after_the_end)
    return met


def _the_loop_stands_while_the_release_asks_for_a_worker(
    monkeypatch: pytest.MonkeyPatch, app: FastAPI, troubled: Callable[[], bool]
) -> list[None]:
    """Longer than the ordinary wait for a worker. The second check of a release comes between that wait's start and its first try."""
    check = async_workers._assert_execution_generation
    checks: list[None] = []
    met: list[None] = []

    def stands(submission: Any) -> None:
        if troubled() and submission.arm.value == "release":
            checks.append(None)
            if len(checks) == 2:
                met.append(None)
                time.sleep(async_workers.ADMISSION_WAIT_SECONDS + 0.2)
        check(submission)

    monkeypatch.setattr(async_workers, "_assert_execution_generation", stands)
    return met


def _no_worker_is_free_when_the_release_asks(monkeypatch: pytest.MonkeyPatch, app: FastAPI, troubled: Callable[[], bool]) -> list[None]:
    """For twice the ordinary wait for a worker, from the first release of the troubled pass."""
    check = async_workers._assert_execution_generation
    admit = async_workers._try_admit
    until: list[float] = []
    met: list[None] = []

    def watched(submission: Any) -> None:
        if troubled() and not until and submission.arm.value == "release":
            until.append(time.monotonic() + 2 * async_workers.ADMISSION_WAIT_SECONDS)
            met.append(None)
        check(submission)

    def nobody_free() -> bool:
        if until and time.monotonic() < until[0]:
            return False
        return admit()

    monkeypatch.setattr(async_workers, "_assert_execution_generation", watched)
    monkeypatch.setattr(async_workers, "_try_admit", nobody_free)
    return met


def _fence(app: FastAPI, session_id: Any) -> Any:
    with app.state.session_engine.connect() as conn:
        return conn.execute(
            select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(session_id))
        ).one()


async def _final_status(app: FastAPI, run_id: Any) -> str:
    """Asks the store itself: the session service needs a worker, and one trouble is that none is free."""
    async with asyncio.timeout(60):
        while True:
            with app.state.session_engine.connect() as conn:
                status: str = conn.execute(select(runs_table.c.status).where(runs_table.c.id == str(run_id))).scalar_one()
            if status not in {"pending", "running"}:
                return status
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trouble",
    [
        pytest.param(_the_release_gets_no_answer_once, id="release-unanswered"),
        pytest.param(_the_acquisition_gets_no_answer_once, id="acquisition-unanswered"),
        pytest.param(_the_lease_has_run_out_at_its_release, id="lease-run-out"),
        pytest.param(_the_loop_stands_while_the_release_asks_for_a_worker, id="loop-stands"),
        pytest.param(_no_worker_is_free_when_the_release_asks, id="no-worker-free"),
    ],
)
async def test_trouble_with_one_statement_of_a_run_lease_ends_neither_the_server_nor_its_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trouble: _Trouble
) -> None:
    run = await kill_before_the_first_effect(monkeypatch, tmp_path)
    second = recovery_app(tmp_path)
    # The run's user asked for its end before the restart: the troubled pass takes the run's lease, ends the run and releases.
    with second.state.session_engine.begin() as conn:
        conn.execute(
            update(runs_table)
            .where(runs_table.c.id == str(run.id))
            .values(cancel_requested_at=datetime.now(UTC), cancellation_source="user", saga_state="cancel_pending")
        )
    folder = Path(second.state.settings.get_payload_store_path())
    away = folder.with_name("payloads-away")
    begun: list[None] = []
    recover = RunRecoveryCoordinator.recover

    async def counted(self: RunRecoveryCoordinator, *args: Any, **named: Any) -> Any:
        begun.append(None)
        # The server's start checks the folder, so it goes away after that check and comes back for the troubled pass.
        if len(begun) == 1:
            folder.rename(away)
        if len(begun) == _TROUBLED_PASS:
            away.rename(folder)
        return await recover(self, *args, **named)

    monkeypatch.setattr(RunRecoveryCoordinator, "recover", counted)
    met = trouble(monkeypatch, second, lambda: len(begun) >= _TROUBLED_PASS)
    pass_often(monkeypatch)
    seen: dict[str, Any] = {}

    async def one_life() -> None:
        async with second.router.lifespan_context(second):
            seen["registry"] = second.state.execution_lease_release_registry
            try:
                seen["final"] = await _final_status(second, run.id)
                # The run has its final status before its lease is released, and a statement without an answer is sent again.
                async with asyncio.timeout(60):
                    while _fence(second, run.session_id).released_at is None or seen["registry"].has_pending_physical_owners():
                        await asyncio.sleep(0.05)
                seen["lease_given_back"] = True
                seen["answer"] = (await request(second, "GET", f"/api/sessions/{run.session_id}/runs")).status_code
            finally:
                seen["draining"] = second.state.instance_draining.is_set()
                seen["stop_begun"] = time.monotonic()

    # The server lives in a task of its own, so a stop that does not end fails this test and does not hold it.
    life = asyncio.create_task(one_life())
    while not life.done() and time.monotonic() - seen.get("stop_begun", time.monotonic()) < _STOP_SECONDS:
        await asyncio.wait({life}, timeout=0.1)
    if not life.done():
        # Let the abandoned stop end, or the end of this test's event loop would wait for it without limit.
        with seen["registry"]._lock:
            seen["registry"]._pending.clear()
        await asyncio.wait({life}, timeout=_STOP_SECONDS)
        pytest.fail(f"the stop had not ended after {_STOP_SECONDS:.0f} s; trouble met: {bool(met)}; before it the server had seen {seen}")
    stop_seconds = time.monotonic() - seen["stop_begun"]

    assert met, "no lease statement met the trouble"
    assert life.exception() is None, seen
    assert (seen["final"], seen["lease_given_back"], seen["answer"], seen["draining"]) == ("cancelled", True, 200, False)
    assert stop_seconds < _STOP_SECONDS
    assert not seen["registry"].has_pending_physical_owners()
    assert _fence(second, run.session_id).released_at is not None
