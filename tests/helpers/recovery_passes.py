"""Recovery passes on a real application: made often, counted, and read back from the log."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from elspeth.web import app as app_module
from elspeth.web.coordination.contracts import RunSagaState
from elspeth.web.process_watchdog_codec import RecoveryReason
from elspeth.web.sessions.protocol import RunRecord
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.recovered_run_app import recovery_app, request


class RecoveryPasses:
    """Recovery passes, made often and counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.done = 0
        periodic, one_pass = app_module._periodic_orphan_cleanup, app_module.RunRecoveryCoordinator.recover

        async def often(*args: Any, interval_seconds: float, **kwargs: Any) -> None:
            await periodic(*args, interval_seconds=0.1, **kwargs)

        async def counted(coordinator: Any, *args: Any, **kwargs: Any) -> Any:
            result = await one_pass(coordinator, *args, **kwargs)
            self.done += 1
            return result

        monkeypatch.setattr(app_module, "_periodic_orphan_cleanup", often)
        monkeypatch.setattr(app_module.RunRecoveryCoordinator, "recover", counted)

    async def more_than_a_sweep_forgives(self, app: FastAPI) -> None:
        """Wait for more passes than the sweep forgives failures in a row, on a server that stays up."""
        watchdog = app.state.process_watchdog
        assert isinstance(watchdog, OwnedTestProcessWatchdog)
        until = self.done + app_module._ORPHAN_CLEANUP_MAX_CONSECUTIVE_FAILURES + 2
        async with asyncio.timeout(60):
            while self.done < until:
                assert RecoveryReason.REQUIRED_WORKER_LOST not in watchdog.reasons, "the sweep ended and took the server with it"
                await asyncio.sleep(0.05)


@asynccontextmanager
async def serving(data_dir: Path) -> AsyncIterator[FastAPI]:
    app = recovery_app(data_dir)
    async with app.router.lifespan_context(app):
        yield app


def wait_log(logs: list[Any], run: RunRecord) -> list[tuple[str, str]]:
    """What the log says about the run being put off, with the cause."""
    return [(entry["event"], entry["cause"]) for entry in logs if "deferred" in entry["event"] and entry["run_id"] == str(run.id)]


async def still_waits(app: FastAPI, run: RunRecord) -> None:
    """The run is as it was admitted: nothing was decided about it, and its user is told of no error."""
    held = await app.state.session_service.get_run(run.id)
    assert held.status == "pending" and held.saga_state is not RunSagaState.RECOVERY_REQUIRED and held.error is None
    shown = await request(app, "GET", f"/api/runs/{run.id}")
    assert shown.status_code == 200 and shown.json()["error"] is None
