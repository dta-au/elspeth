"""Let a test hold on a machine that is slow or stands still for a while.

A busy test machine can stop a whole process for more than the 30 s a session
lease lasts, and can make each commit take many times its usual time. Neither
says anything about the code under test.

``hold_session_leases`` is for a test whose own server must keep its sessions:
the test sets the lease, so that no standstill ends it. A test that checks the
lease sets it itself.

``follow_run`` waits for a run for as long as the run's recorded work moves. It
fails when the run stands still while this process is awake: a wait between two
looks counts for one second at most, so a standstill of the whole process
counts for nothing, however long it was. It does not see a run that is merely slow,
and it does not end a look that never returns: the time limit of the job does.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from elspeth.web.sessions.service import SessionServiceImpl
from tests.helpers.run_progress import landscape_work_counts

_HELD_LEASE_SECONDS = 3600
_STALL_SECONDS = 60.0
_LONGEST_COUNTED_GAP_SECONDS = 1.0


def hold_session_leases(service: SessionServiceImpl) -> None:
    """Leases this service takes from now on outlast any standstill of the test machine."""
    service._session_operation_lease_seconds = _HELD_LEASE_SECONDS


async def follow_run[T](
    app: FastAPI,
    run_id: str,
    look: Callable[[], Awaitable[T]],
    has_ended: Callable[[T], bool],
    *,
    stall_seconds: float = _STALL_SECONDS,
    poll_seconds: float = 0.1,
) -> T:
    """The first ``look()`` at the run for which ``has_ended`` is true, as long as the run gets further."""
    engine = create_engine(app.state.settings.get_landscape_url(), poolclass=NullPool)

    def work() -> object:
        try:
            with engine.connect() as connection:
                return landscape_work_counts(connection, run_id)
        except OperationalError:
            # A store that is busy says nothing about the run's progress.
            return None

    done: object = None
    known: object = None
    quiet, looked_at = 0.0, time.monotonic()
    while True:
        seen = await look()
        if has_ended(seen):
            return seen
        # Keep the last counts while the store is busy: a change to "unknown" and back is no progress.
        counts = await asyncio.to_thread(work)
        known = known if counts is None else counts
        current = (seen, known)
        now = time.monotonic()
        quiet = 0.0 if current != done else quiet + min(now - looked_at, _LONGEST_COUNTED_GAP_SECONDS)
        done, looked_at = current, now
        if quiet >= stall_seconds:
            pytest.fail(f"the run made no progress for {stall_seconds:.0f} s: {seen}")
        await asyncio.sleep(poll_seconds)
