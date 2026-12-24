"""A session store that answers every write with a refusal, as a full or a read-only one does.

The first step of a recovery pass releases ended leases, so it writes. Such an
answer leaves the row for a later pass. It ends neither the server nor its start.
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
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from elspeth.web.execution.recovery import RunRecoveryCoordinator
from tests.helpers.recovered_run_app import recovery_app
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
            await _more_passes(app, passes, 1)
            assert _released(app, sessions) == [True, True]
            registry = app.state.execution_lease_release_registry
            assert not any(registry.ended_run_lease_was_left(session_id) for session_id in sessions)
            assert registry._failures == [] and not app.state.instance_draining.is_set()
    assert len(_left(logs)) == 2
