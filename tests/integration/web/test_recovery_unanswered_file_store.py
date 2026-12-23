"""A file store that gives no answer decides nothing about a run, and stops neither the server nor recovery.

A store that is away answers a read with an operating system error, or its
folder is not there.
"""

from __future__ import annotations

import asyncio
import errno
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from structlog.testing import capture_logs

from elspeth.web import app as app_module
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.coordination.contracts import RunSagaState
from elspeth.web.process_watchdog_codec import RecoveryReason
from elspeth.web.sessions.models import output_storage_reservations_table
from elspeth.web.sessions.protocol import RunRecord
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.recovered_run_app import admit_runs, ended, lose_workers, recovery_app, request, retained_path

_ABSENT = 0
_NO_ANSWER = [
    pytest.param(errno.ESTALE, id="ESTALE"),
    pytest.param(errno.EIO, id="EIO"),
    pytest.param(errno.ETIMEDOUT, id="ETIMEDOUT"),
    pytest.param(_ABSENT, id="folder-absent"),
]


class _Store:
    """The file store: one path in it, or for ``_ABSENT`` its whole folder, is away between ``leave`` and ``come_back``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, folder: Path, path: Path, code: int) -> None:
        self._folder, self._code = folder, code
        self._elsewhere = folder.with_name(f"{folder.name}-elsewhere")
        self._away = False
        real_open, real_lstat = Path.open, Path.lstat

        def refuse(asked: Path) -> None:
            if self._away and code != _ABSENT and asked == path:
                raise OSError(code, os.strerror(code), str(asked))

        def opened(asked: Path, *args: Any, **kwargs: Any) -> Any:
            refuse(asked)
            return real_open(asked, *args, **kwargs)

        def lstat(asked: Path) -> os.stat_result:
            refuse(asked)
            return real_lstat(asked)

        monkeypatch.setattr(Path, "open", opened)
        monkeypatch.setattr(Path, "lstat", lstat)

    def leave(self) -> None:
        self._away = True
        if self._code == _ABSENT:
            self._folder.rename(self._elsewhere)

    def come_back(self) -> None:
        self._away = False
        if self._code == _ABSENT:
            self._elsewhere.rename(self._folder)


class _Passes:
    """Recovery passes, made often and counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.done = 0
        periodic, one_pass = app_module._periodic_orphan_cleanup, app_module.RunRecoveryCoordinator.recover

        async def often(*args: Any, interval_seconds: float, **kwargs: Any) -> None:
            await periodic(*args, interval_seconds=0.1, **kwargs)  # type: ignore[arg-type]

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
async def _serving(data_dir: Path) -> AsyncIterator[FastAPI]:
    app = recovery_app(data_dir)
    async with app.router.lifespan_context(app):
        yield app


def _deferrals(logs: list[Any], run: RunRecord) -> list[tuple[str, str]]:
    return [(entry["event"], entry["cause"]) for entry in logs if "deferred" in entry["event"] and entry["run_id"] == str(run.id)]


async def _waits(app: FastAPI, run: RunRecord) -> None:
    held = await app.state.session_service.get_run(run.id)
    assert held.status == "pending" and held.saga_state is not RunSagaState.RECOVERY_REQUIRED and held.error is None
    shown = await request(app, "GET", f"/api/runs/{run.id}")
    assert shown.status_code == 200 and shown.json()["error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["at-the-start", "in-the-sweep"])
@pytest.mark.parametrize("code", _NO_ANSWER)
async def test_a_run_waits_for_the_store_of_its_kept_input_and_then_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, when: str
) -> None:
    workers_are_back: Callable[[], None] = lose_workers(monkeypatch)
    async with _serving(tmp_path) as first:
        waiting, healthy = await admit_runs(first, tmp_path, 2)
        kept = await retained_path(first, waiting)
    store = _Store(monkeypatch, kept.parent, kept, code)
    passes = _Passes(monkeypatch)
    if when == "at-the-start":
        workers_are_back()
        store.leave()
    with capture_logs() as logs:
        async with _serving(tmp_path) as second:
            if when == "in-the-sweep":
                # The start handed both runs to workers that are lost; the sweep finds them again.
                store.leave()
                workers_are_back()
            await passes.more_than_a_sweep_forgives(second)
            await _waits(second, waiting)
            if code == _ABSENT:
                # Both kept inputs are in the folder that is away.
                await _waits(second, healthy)
            else:
                assert (await ended(second, healthy)).status == "completed"
            assert _deferrals(logs, waiting) == [("run_recovery_deferred", "file_store_unanswered")]

            store.come_back()
            assert (await ended(second, waiting)).status == "completed"
            assert (await ended(second, healthy)).status == "completed"
            await passes.more_than_a_sweep_forgives(second)
    assert _deferrals(logs, waiting) == [
        ("run_recovery_deferred", "file_store_unanswered"),
        ("run_recovery_no_longer_deferred", "file_store_unanswered"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", _NO_ANSWER)
async def test_a_completed_run_is_closed_when_the_store_of_its_output_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """The store leaves between the last row and the closing step, for the run's own worker and for recovery alike."""
    workers_are_back = lose_workers(monkeypatch)
    async with _serving(tmp_path) as first:
        (run,) = await admit_runs(first, tmp_path, 1)
    output = tmp_path / "outputs" / str(run.session_id) / "output.csv"
    store = _Store(monkeypatch, tmp_path / "outputs", output, code)
    passes = _Passes(monkeypatch)
    finalize = BlobServiceImpl.finalize_run_output_blobs
    closings = 0

    async def closing(self: BlobServiceImpl, *args: Any, **kwargs: Any) -> Any:
        nonlocal closings
        closings += 1
        if closings == 1:
            store.leave()
        return await finalize(self, *args, **kwargs)

    monkeypatch.setattr(BlobServiceImpl, "finalize_run_output_blobs", closing)

    workers_are_back()
    async with _serving(tmp_path) as second:

        def counted_bytes() -> int:
            reserved = output_storage_reservations_table
            with second.state.session_engine.connect() as conn:
                size: int = conn.execute(select(reserved.c.size_bytes).where(reserved.c.target_path == str(output))).scalar_one()
            return size

        completed = await ended(second, run)
        assert (completed.status, completed.error) == ("completed", None)
        await passes.more_than_a_sweep_forgives(second)
        assert closings > 2, "recovery tries the closing step again"
        left = await second.state.session_service.get_run(run.id)
        assert (left.status, left.error) == ("completed", None) and left.saga_state is not RunSagaState.TERMINAL
        assert counted_bytes() > 0

        store.come_back()
        async with asyncio.timeout(60):
            while (await second.state.session_service.get_run(run.id)).saga_state is not RunSagaState.TERMINAL:
                await asyncio.sleep(0.05)
        closed = await second.state.session_service.get_run(run.id)
        assert (closed.status, closed.error) == ("completed", None)
        assert counted_bytes() == output.stat().st_size > 0
