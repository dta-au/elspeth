"""A cancel or a server stop that finds a run waiting for the audit database's write lock ends the run as with the lock free.

After a cancel the run waits until the lock is released. Then it decides the
row in work, writes the finished rows and ends as cancelled. A server that
stops leaves the lock some time, so that the finished rows are written if it is
released by then. A lost session and a dead process end the wait at once.
"""

from __future__ import annotations

import asyncio
import csv
import multiprocessing
import os
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from multiprocessing.connection import Connection as Pipe
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from elspeth.core.landscape import LandscapeDB, database, held_locks
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.execution import recovery
from elspeth.web.sessions.engine import create_session_engine
from tests.helpers.recovered_run_app import pass_often
from tests.integration.pipeline.test_run_waits_for_held_locks import _Holder, _shorten_requests
from tests.integration.web.test_a_stopping_server_leaves_its_runs import _next_server, _stored
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _recover_until_settled, _run_with_a_held_write
from tests.integration.web.test_run_outlives_its_server_process import _PASSED, _recorded, _the_dead_servers_deadlines_are

_DIED = 75

#: Longer than every limit of a caller that is not a run, and than the look for a stop.
_WELL_AFTER_THE_CANCEL = 2.0


@pytest.fixture
def deployment(tmp_path: Path) -> ActivationTarget:
    (tmp_path / "control").mkdir(mode=0o700)
    (tmp_path / "data").mkdir(mode=0o700)
    return ActivationTarget(tmp_path / "control" / "record", "web", 1)


@asynccontextmanager
async def _run_that_waits(
    data: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, *, input_kept: bool = True
) -> AsyncIterator[tuple[_HeldRun, _Holder]]:
    """The first row is finished and not yet written, and the second one waits in its step's write."""
    holder = _Holder(data / "runs" / "audit.db", at_most=100)
    _shorten_requests(monkeypatch, holder)
    # In place of the shipped 80 s, so that a hold of some seconds outlasts it.
    monkeypatch.setattr(database, "DEFAULT_RUN_LIVENESS_WINDOW_SECONDS", 0.6)
    process, begun = PassThrough.process, 0

    def locked_at_the_second(self: PassThrough, row: Any, ctx: Any) -> Any:
        nonlocal begun
        begun += 1
        if begun == 2:
            holder.take(None)
        return process(self, row, ctx)

    monkeypatch.setattr(PassThrough, "process", locked_at_the_second)
    try:
        async with _run_with_a_held_write(
            data, monkeypatch, hold="progress event", deployment=deployment, snapshot_for_resume=input_kept, through_a_transform=True
        ) as run:
            run.release.set()
            await run.until(holder.taken.is_set)
            # The write waits by now.
            await asyncio.sleep(0.5)
            yield run, holder
    finally:
        holder.end()


@asynccontextmanager
async def _cancelled_run_that_waits(
    data: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> AsyncIterator[tuple[_HeldRun, _Holder]]:
    async with _run_that_waits(data, monkeypatch, deployment) as (run, holder):
        cancelled = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
        assert cancelled.status_code == 200, cancelled.text
        yield run, holder


def _audit(data: Path, query: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(data / "runs" / "audit.db", timeout=30)
    try:
        return connection.execute(query).fetchall()
    finally:
        connection.close()


def _undecided(data: Path) -> dict[str, int]:
    """What would look as if it waited for a resume."""
    return {
        "attempts": len(_audit(data, "SELECT 1 FROM node_states WHERE status = 'open'")),
        "claims": len(_audit(data, "SELECT 1 FROM token_work_items WHERE lease_owner IS NOT NULL")),
        "rows": len(
            _audit(data, "SELECT 1 FROM tokens WHERE token_id NOT IN (SELECT token_id FROM token_outcomes WHERE completed = 1)"),
        ),
        "rows decided twice": len(
            _audit(data, "SELECT token_id FROM token_outcomes WHERE completed = 1 GROUP BY token_id HAVING count(*) > 1")
        ),
    }


_NOTHING = {"attempts": 0, "claims": 0, "rows": 0, "rows decided twice": 0}

# As after any process death: the next pass records the cancel for the run and decides no row of it.
_LEFT_BY_AN_EARLY_END = {
    "attempts": 1,
    "claims": 2,
    "rows": 2,
    "rows decided twice": 0,
    "pending": 2,
    "closure": "open",
    "written": [],
}


def _written(output_file: Path) -> list[str]:
    if not output_file.exists():
        return []
    with output_file.open(newline="") as handle:
        return [row["id"] for row in csv.DictReader(handle)]


async def _accounting(app: Any, run_id: str) -> Any:
    """What the page of the run says of its rows."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post("/api/auth/login", json={"username": "testuser", "password": "testpass123"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        answer = await client.get(f"/api/runs/{run_id}", headers=headers)
    assert answer.status_code == 200, answer.text
    return answer.json()["accounting"]


async def _left(data: Path, app: Any, run_id: str, output_file: Path) -> dict[str, Any]:
    accounting = await _accounting(app, run_id)
    return {
        **_undecided(data),
        "pending": accounting["tokens"]["pending"],
        "closure": accounting["integrity"]["closure"],
        "written": _written(output_file),
    }


@pytest.mark.integration
@pytest.mark.parametrize("released", ["with the cancel", "while recovery passes come by"])
@_bounded
async def test_a_cancelled_run_ends_as_with_the_lock_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, released: str
) -> None:
    passes = 0
    recover = recovery.RunRecoveryCoordinator.recover

    async def counted(self: recovery.RunRecoveryCoordinator, *, early: bool = False) -> frozenset[str]:
        nonlocal passes
        undecided = await recover(self, early=early)
        passes += 1
        return undecided

    monkeypatch.setattr(recovery.RunRecoveryCoordinator, "recover", counted)
    pass_often(monkeypatch)
    data = tmp_path / "data"
    async with _cancelled_run_that_waits(data, monkeypatch, deployment) as (run, holder):
        if released == "while recovery passes come by":
            before = passes
            await asyncio.sleep(_WELL_AFTER_THE_CANCEL)
            await run.until(lambda: passes >= before + 3)
            waiting = await run.status()
            assert (waiting["status"], waiting["cancel_requested"]) == ("running", True)
            assert not run.thread_has_left_the_run()
        holder.release.set()
        await run.until(lambda: run.stored_terminal_events() != [])
        await run.until(run.thread_has_left_the_run)
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("interrupted", "cancelled", ["cancelled"])
        assert _undecided(data) == _NOTHING
        assert _written(run.output_file) == ["1", "2"]
        accounting = (await run.status())["accounting"]
        assert (accounting["tokens"]["pending"], accounting["integrity"]["closure"]) == (0, "closed")
        # The end is final: passes that come later leave everything as it is.
        before = passes
        await run.until(lambda: passes >= before + 3)
        assert (run.stored_status(), run.stored_terminal_events(), _written(run.output_file)) == ("cancelled", ["cancelled"], ["1", "2"])
        assert _undecided(data) == _NOTHING


@pytest.mark.integration
@_bounded
async def test_a_server_stop_ends_the_wait_of_a_cancelled_run_and_the_next_server_records_the_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    data = tmp_path / "data"
    monkeypatch.setattr(held_locks, "_AFTER_A_STOP_SECONDS", 1.0)
    async with _cancelled_run_that_waits(data, monkeypatch, deployment) as (run, holder):
        await asyncio.sleep(_WELL_AFTER_THE_CANCEL)
        assert not run.thread_has_left_the_run()
        await asyncio.wait_for(run.app_lifetime.aclose(), 30)
        assert not holder.release.is_set()
        assert run.thread_has_left_the_run()
        assert (run.stored_status(), run.audit_status()) == ("running", "running")
        holder.end()
        with LandscapeDB.from_url(str(run.settings.landscape_url), create_tables=False) as audit:
            _the_dead_servers_deadlines_are(_PASSED, run.session_engine, audit.engine)
        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            assert _stored(engine, run.run_id) == ("cancelled", ["cancelled"])
            assert run.audit_status() == "interrupted"
            assert await _left(data, app, run.run_id, run.output_file) == _LEFT_BY_AN_EARLY_END


@pytest.mark.integration
@_bounded
async def test_a_cancelled_run_that_lost_its_session_does_not_go_on_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    guard, lost = SessionOperationLease.guard_running_pipeline, threading.Event()

    def check(lease: SessionOperationLease) -> None:
        if lost.is_set():
            raise SessionOperationFenceLost(FenceLossReason.STALE_EPOCH)
        guard(lease)

    monkeypatch.setattr(SessionOperationLease, "guard_running_pipeline", check)
    async with _cancelled_run_that_waits(tmp_path / "data", monkeypatch, deployment) as (run, holder):
        await asyncio.sleep(_WELL_AFTER_THE_CANCEL)
        assert not run.thread_has_left_the_run()
        lost.set()
        await asyncio.wait_for(run.until(run.thread_has_left_the_run), 15)
        assert not holder.release.is_set()
        assert (run.stored_status(), run.audit_status()) == ("running", "running")
        lost.clear()
        holder.end()
        with LandscapeDB.from_url(str(run.settings.landscape_url), create_tables=False) as audit:
            _the_dead_servers_deadlines_are(_PASSED, run.session_engine, audit.engine)
        await _recover_until_settled(run)
        assert (run.stored_status(), run.stored_terminal_events(), run.audit_status()) == ("cancelled", ["cancelled"], "interrupted")
        assert await _left(tmp_path / "data", run.app, run.run_id, run.output_file) == _LEFT_BY_AN_EARLY_END


def _cancel_a_waiting_run_and_die(root: Path, report: Pipe) -> None:
    async def serve() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            deployment = ActivationTarget(root / "control" / "record", "web", 1)
            async with _cancelled_run_that_waits(root / "data", monkeypatch, deployment) as (run, _holder):
                await asyncio.sleep(_WELL_AFTER_THE_CANCEL)
                report.send((run.run_id, run.settings, run.output_file, run.thread_has_left_the_run()))
                report.close()
                # No cleanup runs: no lease, seat, claim or worker registration is given back.
                os._exit(_DIED)

    asyncio.run(serve())


async def _report_of_a_death(serve: Callable[..., None], *args: Any) -> Any:
    """Run ``serve`` in a process of its own until it kills itself, and return what it reported before."""
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    server = context.Process(target=serve, args=(*args, sender))
    server.start()
    sender.close()
    try:
        report = await asyncio.to_thread(receiver.recv)
        await asyncio.to_thread(server.join, 30)
        assert server.exitcode == _DIED
        return report
    finally:
        if server.is_alive():
            server.kill()
            server.join(10)


async def _until_an_end_is_stored(engine: Any, audit: LandscapeDB, run_id: str) -> None:
    deadline = asyncio.get_running_loop().time() + 60
    while _stored(engine, run_id)[1] == []:
        assert asyncio.get_running_loop().time() < deadline, f"no pass ended the run: {_recorded(engine, audit.engine, run_id)}"
        await asyncio.sleep(0.05)


@pytest.mark.integration
@_bounded
async def test_a_cancelled_run_whose_process_died_while_it_waited_is_recorded_as_cancelled(
    tmp_path: Path, deployment: ActivationTarget
) -> None:
    run_id, settings, output_file, had_left = await _report_of_a_death(_cancel_a_waiting_run_and_die, tmp_path)
    assert not had_left
    async with _next_server_after_a_death(settings, deployment) as (app, audit):
        engine = app.state.session_engine
        await _until_an_end_is_stored(engine, audit, run_id)
        recorded = _recorded(engine, audit.engine, run_id)
        assert (recorded["page"], recorded["last events"], recorded["audit"]) == ("cancelled", ["cancelled"], "interrupted")
        assert await _left(tmp_path / "data", app, run_id, output_file) == _LEFT_BY_AN_EARLY_END


@asynccontextmanager
async def _next_server_after_a_death(settings: Any, deployment: ActivationTarget) -> AsyncIterator[tuple[Any, LandscapeDB]]:
    with LandscapeDB.from_url(settings.get_landscape_url(), create_tables=False) as audit:
        sessions = create_session_engine(settings.get_session_db_url())
        _the_dead_servers_deadlines_are(_PASSED, sessions, audit.engine)
        sessions.dispose()
        async with _next_server(settings, deployment) as app:
            yield app, audit


@pytest.mark.integration
@pytest.mark.parametrize("input_kept", [True, False], ids=["input-kept", "input-not-kept"])
@_bounded
async def test_a_stopping_server_writes_the_finished_rows_when_the_lock_is_released_in_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, input_kept: bool
) -> None:
    """The next server cannot go on with a run whose input was not kept, so its finished rows are written now or never."""
    data = tmp_path / "data"
    async with _run_that_waits(data, monkeypatch, deployment, input_kept=input_kept) as (run, holder):
        service = run.app.state.execution_service

        async def release_after_the_stop() -> None:
            while not service._shutdown_join_declared:
                await asyncio.sleep(0.01)
            await asyncio.sleep(1.0)
            assert not run.thread_has_left_the_run()
            holder.release.set()

        releasing = asyncio.create_task(release_after_the_stop())
        await run.app_lifetime.aclose()
        await releasing
        assert (run.stored_status(), run.audit_status()) == ("running", "interrupted")
        assert _written(run.output_file) == ["1", "2"]
        async with _next_server(run.settings, deployment) as app:
            engine = app.state.session_engine
            await run.until(lambda: _stored(engine, run.run_id)[1] != [])
            if input_kept:
                assert _stored(engine, run.run_id) == ("completed", ["completed"])
                assert _written(run.output_file) == ["1", "2", "3"]
            else:
                assert _stored(engine, run.run_id) == ("cancelled", ["cancelled"])
                assert _written(run.output_file) == ["1", "2"]
            assert _undecided(data) == _NOTHING


def _stop_beside_a_held_lock_and_be_killed(root: Path, input_kept: bool, report: Pipe) -> None:
    async def serve() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            deployment = ActivationTarget(root / "control" / "record", "web", 1)
            async with _run_that_waits(root / "data", monkeypatch, deployment, input_kept=input_kept) as (run, _holder):
                stopping = asyncio.create_task(run.app_lifetime.aclose())
                while not run.app.state.execution_service._shutdown_join_declared:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(1.0)
                report.send((run.run_id, run.settings, run.output_file, run.thread_has_left_the_run() or stopping.done()))
                report.close()
                os._exit(_DIED)

    asyncio.run(serve())


@pytest.mark.integration
@pytest.mark.parametrize("input_kept", [True, False], ids=["input-kept", "input-not-kept"])
@_bounded
async def test_a_server_killed_while_its_stop_waits_for_the_lock_leaves_a_run_that_the_next_one_goes_on_with(
    tmp_path: Path, deployment: ActivationTarget, input_kept: bool
) -> None:
    """A platform may end the process sooner than the lock gets its time."""
    run_id, settings, output_file, had_ended = await _report_of_a_death(_stop_beside_a_held_lock_and_be_killed, tmp_path, input_kept)
    assert not had_ended
    async with _next_server_after_a_death(settings, deployment) as (app, audit):
        engine = app.state.session_engine
        await _until_an_end_is_stored(engine, audit, run_id)
        recorded = _recorded(engine, audit.engine, run_id)
        # Nothing was written before the kill, and nothing is counted as written that is not.
        accounting = await _accounting(app, run_id)
        written = _written(output_file)
        assert accounting["tokens"]["succeeded"] == len(written)
        if input_kept:
            assert (recorded["page"], recorded["audit"], written) == ("completed", "completed", ["1", "2", "3"])
            assert _undecided(tmp_path / "data")["rows"] == 0
        else:
            assert (recorded["page"], recorded["audit"], written) == ("cancelled", "interrupted", [])
