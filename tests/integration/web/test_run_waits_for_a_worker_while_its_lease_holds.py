"""A run's own calls wait for a shared worker while the run's lease holds.

Through the real routes, execution service, engine and session store: a run is
held at one of its writes, every place of the shared worker pool is taken by
other work, and the write is let go. Nothing of the run has been sent while it
waits for a worker, so the wait decides nothing: the run goes on when a worker
is free, however long that took, and it ends at once when its lease is lost.
Only the taken pool, the hold, the lost lease and one bound are test-made.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from elspeth.web import async_workers
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.coordination.contracts import FenceLossReason, SessionOperationFenceLost
from elspeth.web.coordination.upkeep_engine import lease_upkeep_authority
from elspeth.web.execution import service as service_module
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write
from tests.integration.web.test_run_outcome_follows_the_audit_record import _output_ids


@asynccontextmanager
async def _every_shared_worker_taken() -> AsyncIterator[threading.Event]:
    """Every place of the shared pool, working and waiting, is taken until the yielded event is set."""
    free = threading.Event()
    taken = [asyncio.create_task(run_sync_in_worker(free.wait, 60)) for _ in range(async_workers.ADMISSION_CAPACITY)]
    try:
        async with asyncio.timeout(20):
            while async_workers.outstanding_admissions() < async_workers.ADMISSION_CAPACITY:
                await asyncio.sleep(0.01)
        yield free
    finally:
        free.set()
        await asyncio.gather(*taken, return_exceptions=True)


def _what_the_server_recorded(run: _HeldRun) -> dict[str, Any]:
    registry = run.app.state.execution_service.execution_lease_release_registry
    return {"recorded": list(registry._failures), "server stops": run.app.state.instance_draining.is_set()}


async def _a_run_whose_call_waits_for_a_worker(run: _HeldRun, *, seconds: float) -> int:
    """Let the held write go into a full pool and watch it for ``seconds``. Returns the number of calls sent so far.

    While it waits the run's thread sends nothing more, has not left the run,
    and no end is stored for the run.
    """
    sent = len(run.bridged)
    run.release.set()
    waited_from = time.monotonic()
    while time.monotonic() - waited_from < seconds:
        await asyncio.sleep(0.05)
        still_waiting = {
            "calls sent since": run.bridged[sent:],
            "thread left the run": run.thread_has_left_the_run(),
            "stored status": run.stored_status(),
            "pool": async_workers.outstanding_admissions() >= async_workers.ADMISSION_CAPACITY,
        }
        assert still_waiting == {
            "calls sent since": [],
            "thread left the run": False,
            "stored status": "running",
            "pool": True,
        }, f"after {time.monotonic() - waited_from:.1f} s of a full pool"
    return sent


async def _goes_on_and_ends_with_every_row_once(run: _HeldRun) -> None:
    await run.until(run.thread_has_left_the_run)
    await run.until(lambda: run.stored_terminal_events() != [])
    assert {
        "audit": run.audit_status(),
        "sessions": run.stored_status(),
        "terminal events": run.stored_terminal_events(),
        "terminal writes by the run's own thread": run.terminal_writes(),
        "rows": sorted(_output_ids(run)),
        **_what_the_server_recorded(run),
    } == {
        "audit": "completed",
        "sessions": "completed",
        "terminal events": ["completed"],
        "terminal writes by the run's own thread": [("completed", "written")],
        "rows": ["1", "2", "3"],
        "recorded": [],
        "server stops": False,
    }


@pytest.mark.integration
@_bounded
async def test_a_run_goes_on_after_every_shared_worker_was_taken_for_some_seconds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A user's request is refused after one second of a full pool; a run is not ended by it."""
    async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
        async with _every_shared_worker_taken() as free:
            await _a_run_whose_call_waits_for_a_worker(run, seconds=4.0)
            free.set()
        await _goes_on_and_ends_with_every_row_once(run)


@pytest.mark.integration
@_bounded
async def test_a_wait_for_a_worker_longer_than_the_bound_of_one_call_does_not_use_that_bound_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound of one call from the run's thread counts what was sent, and a call waiting for a worker was not sent.

    The bound is 4 s here and the pool is full for 7 s. A call that is given up
    is never sent again and the run is left to recovery; this run is finished
    by its own thread.
    """
    bound, full_for = 4.0, 7.0
    async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
        held_since = time.monotonic()
        async with _every_shared_worker_taken() as free:
            monkeypatch.setattr(service_module, "_LOOP_BRIDGE_GIVE_UP_SECONDS", bound)
            before_the_wait = time.monotonic() - held_since
            if before_the_wait > bound - 2.0:
                pytest.fail(f"the test's own setup took {before_the_wait:.1f} s of the {bound:.0f} s bound; nothing was measured")
            await _a_run_whose_call_waits_for_a_worker(run, seconds=full_for)
            free.set()
        await _goes_on_and_ends_with_every_row_once(run)
        assert not run.cancelled.is_set()


@pytest.mark.integration
@_bounded
async def test_a_run_whose_lease_is_lost_while_its_call_waits_for_a_worker_stops_waiting_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait lasts while the lease holds and no longer: no worker ever comes free here."""
    async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
        registry = run.app.state.execution_service.execution_lease_release_registry
        (obligation,) = tuple(registry._pending.values())
        lease, run_context = obligation.lease, obligation.context
        async with _every_shared_worker_taken():
            sent = await _a_run_whose_call_waits_for_a_worker(run, seconds=2.5)

            # The store's answer to the next heartbeat: this lease has ended.
            upkeep = lease_upkeep_authority(run.app.state.session_service.session_operation_authority)
            real_renew = upkeep.renew

            def renew(context: Any, *args: Any, **kwargs: Any) -> Any:
                if context == run_context:
                    raise SessionOperationFenceLost(FenceLossReason.LEASE_EXPIRED)
                return real_renew(context, *args, **kwargs)

            monkeypatch.setattr(upkeep, "renew", renew)
            await asyncio.wait_for(lease.wait_until_lost(), 30)
            lost_at = time.monotonic()
            await run.until(lambda: len(run.bridged) > sent or run.thread_has_left_the_run())
            the_call_ended_after = time.monotonic() - lost_at
            # No worker came free: the run's thread leaves the run all the same.
            await run.until(run.thread_has_left_the_run)
            assert async_workers.outstanding_admissions() >= async_workers.ADMISSION_CAPACITY
        assert the_call_ended_after < 2.0, f"the waiting call ended {the_call_ended_after:.1f} s after the lease was lost"
