"""A session store that answers every write with a refusal, as a full or a read-only one does.

The first step of a recovery pass releases ended leases, so it writes. Such an
answer leaves the row for a later pass. It ends neither the server nor its start.
A pass at work also takes the write lock to list the runs that wait, and to look
at what a deleted session left behind. Both wait for a later pass in the same way.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from elspeth.web import app as app_module
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.sessions.models import runs_table
from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.recovered_run_app import recovery_app
from tests.helpers.session_store_errors import busy_store
from tests.integration.web.test_archive_leftovers import _GOOD, _leave_behind
from tests.unit.web.coordination import test_ended_run_leases as ended_run_leases


class _RefusesWrites:
    """While ``on``, SQLite itself refuses each write of the application with its code for a read-only database."""

    def __init__(self, app: FastAPI) -> None:
        self.on = False
        self._engine = app.state.session_engine
        event.listen(self._engine, "checkout", self._checkout)

    def _checkout(self, connection: Any, _record: Any, _proxy: Any) -> None:
        connection.execute(f"PRAGMA query_only = {'ON' if self.on else 'OFF'}")

    def turn_on(self) -> None:
        self.on = True
        with pytest.raises(OperationalError) as refused, self._engine.begin() as connection:
            connection.exec_driver_sql("UPDATE session_operation_fences SET operation_epoch = operation_epoch")
        assert refused.value.orig.sqlite_errorcode == sqlite3.SQLITE_READONLY


def _ended_leases_of_this_server(app: FastAPI) -> list[str]:
    engine, owner = app.state.session_engine, app.state.session_service.session_operation_owner_instance_id
    sessions = [ended_run_leases._session(engine) for _ in range(2)]
    for session_id in sessions:
        ended_run_leases._hold(engine, session_id, owner=owner)
    return sessions


def _released(app: FastAPI, sessions: list[str]) -> list[bool]:
    return [ended_run_leases._row(app.state.session_engine, session_id)["released_at"] is not None for session_id in sessions]


def _stored_run(app: FastAPI, run_id: str) -> dict[str, Any]:
    with app.state.session_engine.connect() as connection:
        return dict(connection.execute(select(runs_table).where(runs_table.c.id == run_id)).mappings().one())


def _left(logs: list[Any]) -> list[tuple[str, str]]:
    return sorted(
        (entry["session_id"], entry["error_type"]) for entry in logs if entry["event"] == "session_operation.ended_run_lease_left"
    )


def _count_passes(monkeypatch: pytest.MonkeyPatch, before_the_first: Callable[[], None]) -> list[BaseException | None]:
    """How each recovery pass ended, in order, the pass of the server's start included."""
    ended: list[BaseException | None] = []
    recover = RunRecoveryCoordinator.recover

    async def counted(self: RunRecoveryCoordinator, *, early: bool = False) -> frozenset[str]:
        if not ended:
            before_the_first()
        try:
            undecided = await recover(self, early=early)
        except BaseException as error:
            ended.append(error)
            raise
        ended.append(None)
        return undecided

    monkeypatch.setattr(RunRecoveryCoordinator, "recover", counted)
    return ended


async def _more_passes(app: FastAPI, passes: list[BaseException | None], count: int) -> None:
    """Ask for passes until ``count`` more have ended, or the server is asked to stop."""
    due = len(passes) + count
    async with asyncio.timeout(60):
        while len(passes) < due and not app.state.instance_draining.is_set():
            app.state.execution_service._early_recovery_passes.request(str(uuid4()))
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("refuses_from", ["a pass at work", "the pass of the start"])
async def test_the_server_stays_up_and_releases_the_leases_once_the_store_takes_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refuses_from: str
) -> None:
    app = recovery_app(tmp_path)
    store = _RefusesWrites(app)
    sessions: list[str] = []

    def refuse() -> None:
        sessions.extend(_ended_leases_of_this_server(app))
        store.turn_on()

    at_the_start = refuses_from == "the pass of the start"
    passes = _count_passes(monkeypatch, refuse if at_the_start else lambda: None)
    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            if not at_the_start:
                refuse()
            await _more_passes(app, passes, 3)
            assert (set(passes), app.state.instance_draining.is_set()) == ({None}, False)
            assert _released(app, sessions) == [False, False]
            assert _left(logs) == [(session_id, "OperationalError") for session_id in sorted(sessions)]

            store.on = False
            await _more_passes(app, passes, 2)  # the first may have begun while the store still refused
            assert _released(app, sessions) == [True, True]
            registry = app.state.execution_lease_release_registry
            assert not any(registry.ended_run_lease_was_left(session_id) for session_id in sessions)
            assert registry._failures == [] and not app.state.instance_draining.is_set()
    assert len(_left(logs)) == 2


def _said(logs: list[Any], *events: str) -> list[tuple[str, str]]:
    return [(entry["event"], entry["error_type"]) for entry in logs if entry["event"] in events]


@pytest.mark.asyncio
async def test_the_server_stays_up_while_runs_wait_for_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The list of the waiting runs is refused as well. Nothing is decided about them, and that is said once."""
    app = recovery_app(tmp_path)
    store = _RefusesWrites(app)
    engine = app.state.session_engine
    passes = _count_passes(monkeypatch, lambda: None)
    said = ("run_recovery_list_refused", "run_recovery_list_answered")
    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            sessions = _ended_leases_of_this_server(app)
            runs = [ended_run_leases._run(engine, session_id) for session_id in sessions]
            before = [_stored_run(app, run_id) for run_id in runs]
            store.turn_on()
            await _more_passes(app, passes, 3)
            assert (set(passes), app.state.instance_draining.is_set()) == ({None}, False)
            assert _released(app, sessions) == [False, False]
            assert _said(logs, *said) == [("run_recovery_list_refused", "OperationalError")]
            assert [_stored_run(app, run_id) for run_id in runs] == before

            store.on = False
            await _more_passes(app, passes, 2)  # the first may have begun while the store still refused
            assert _released(app, sessions) == [True, True]
            assert _said(logs, *said)[1:] == [("run_recovery_list_answered", "OperationalError")]
            assert app.state.execution_lease_release_registry._failures == [] and not app.state.instance_draining.is_set()


@pytest.mark.asyncio
async def test_a_store_that_refuses_the_list_from_the_start_keeps_the_server_from_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = recovery_app(tmp_path)
    store = _RefusesWrites(app)

    def refuse() -> None:
        ended_run_leases._run(app.state.session_engine, ended_run_leases._session(app.state.session_engine))
        store.turn_on()

    passes = _count_passes(monkeypatch, refuse)
    with pytest.raises(OperationalError, match="readonly"):
        async with app.router.lifespan_context(app):
            pytest.fail("the server started")
    assert [type(ended) for ended in passes] == [OperationalError]


@pytest.mark.asyncio
async def test_a_fault_of_the_programs_own_code_in_the_list_still_ends_the_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = recovery_app(tmp_path)
    passes = _count_passes(monkeypatch, lambda: None)

    async def faulty(_self: SessionServiceImpl) -> None:
        raise TypeError("a fault of the program")

    with pytest.raises(ExceptionGroup) as ended:
        async with app.router.lifespan_context(app):
            monkeypatch.setattr(SessionServiceImpl, "list_recoverable_run_records", faulty)
            await _more_passes(app, passes, 1)
            async with asyncio.timeout(60):
                await app.state.instance_draining.wait()
    assert [type(end) for end in passes] == [type(None), TypeError]
    assert ended.value.subgroup(TypeError) is not None


@pytest.mark.asyncio
async def test_a_busy_store_is_no_refusal_of_the_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pass fails for the task that asked for it, which counts and reports such passes itself."""
    app = recovery_app(tmp_path)
    passes = _count_passes(monkeypatch, lambda: None)

    async def busy(_self: SessionServiceImpl) -> None:
        raise busy_store()

    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            monkeypatch.setattr(SessionServiceImpl, "list_recoverable_run_records", busy)
            await _more_passes(app, passes, 1)
            assert [type(ended) for ended in passes] == [type(None), OperationalError]
            assert not app.state.instance_draining.is_set()
    assert _said(logs, "run_recovery_list_refused") == []


@pytest.mark.asyncio
async def test_the_runs_do_not_wait_for_the_cleanup_that_the_store_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A periodic pass first looks at what a deleted session left behind, under the write lock."""
    for name in ("blobs", "outputs", "runs"):
        (tmp_path / name).mkdir()
    app = recovery_app(tmp_path)
    store = _RefusesWrites(app)
    passes = _count_passes(monkeypatch, lambda: None)
    periodic = app_module._periodic_orphan_cleanup

    async def often(*args: Any, **kwargs: Any) -> None:
        await periodic(*args, **{**kwargs, "interval_seconds": 0.1})

    async def more(count: int) -> None:
        due = len(passes) + count
        async with asyncio.timeout(60):
            while len(passes) < due and not app.state.instance_draining.is_set():
                await asyncio.sleep(0.05)

    monkeypatch.setattr(app_module, "_periodic_orphan_cleanup", often)
    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            store.turn_on()
            leftover = _leave_behind(tmp_path, _GOOD)
            await more(3)
            assert (set(passes), app.state.instance_draining.is_set()) == ({None}, False)
            assert leftover.session_dir.exists()
            pending = [entry for entry in logs if entry["event"] == "periodic_archive_cleanup_pending"]
            assert {entry["exc_class"] for entry in pending} == {"OperationalError"}

            store.on = False
            await more(2)
            assert not leftover.session_dir.exists() and not app.state.instance_draining.is_set()
