"""A run whose watcher ended by a fault of this process is stopped, but by nobody.

Through the real routes, execution service, engine and session store. Each run
has a watcher that carries a stored cancel and the loss of the run's lease to
the run's thread. When that watcher ends by an error of its own that is no
answer of the session store, its run is stopped. No user asked for that stop
and the run's lease is healthy, so neither store may hold an end for the run:
the next server takes it up. Only the hold and the watcher's error are
test-made.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from tests.integration.web.test_execute_terminal_write_held import _bounded, _run_with_a_held_write


class _WatcherFault(Exception):
    """An error of the watcher's own, which says nothing about the session store or the lease."""


@pytest.mark.integration
@pytest.mark.xfail(
    strict=True,
    reason="needs the rule that tells a stop nobody asked for from a user's cancel, which another branch brings",
)
@_bounded
async def test_a_run_whose_watcher_ended_by_its_own_fault_holds_no_end_in_either_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left_behind: dict[str, dict[str, object]] = {}
    recorded: list[BaseException] = []
    fault = _WatcherFault("the watcher's own fault")
    # The application reports the watcher's error when it closes.
    with pytest.raises(ExceptionGroup, match="Application lifecycle obligations failed"):
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
            execution = run.app.state.execution_service
            registry = execution.execution_lease_release_registry
            (obligation,) = tuple(registry._pending.values())
            lease = obligation.lease
            sessions = execution._session_service
            read_run = sessions.get_run

            async def read_run_unless_the_watcher_asks(run_id: UUID, *args: Any, **kwargs: Any) -> Any:
                asking = asyncio.current_task()
                if asking is not None and asking.get_name() == f"execution-operation-loss-{run.run_id}":
                    raise fault
                return await read_run(run_id, *args, **kwargs)

            monkeypatch.setattr(sessions, "get_run", read_run_unless_the_watcher_asks)
            # The watcher's next poll ends it, and the application takes note.
            await run.until(run.app.state.instance_draining.is_set)
            recorded = list(registry._failures)
            lease_before = (str(lease.disposition), lease.seconds_left() is not None and lease.seconds_left() > 0.0)
            run.release.set()
            await run.until(run.thread_has_left_the_run)
            left_behind = {
                "sessions": {"status": run.stored_status(), "terminal events": run.stored_terminal_events()},
                "audit": {"status": run.audit_status(), "terminal writes": run.terminal_writes()},
            }
            run.drop_the_unreleased_lease_obligation()
    assert any(error is fault for error in recorded)
    # The lease was healthy when the stop was set: nothing but the watcher's own fault asked for it.
    assert lease_before == ("active", True)
    assert left_behind == {
        "sessions": {"status": "running", "terminal events": []},
        "audit": {"status": "running", "terminal writes": []},
    }
