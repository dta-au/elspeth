"""The wait for a run ends at a standstill of the run, and only then."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from sqlalchemy.exc import OperationalError
from tests.helpers import standstill


def _app(tmp_path: Path) -> FastAPI:
    app = FastAPI()
    app.state.settings = SimpleNamespace(get_landscape_url=lambda: f"sqlite:///{tmp_path / 'landscape.db'}")
    return app


async def _follow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counts: Callable[[int], object], looks: int) -> str:
    """Follow a run that ends after ``looks`` looks; ``counts`` gives its recorded work at each read."""
    reads = seen = 0

    def work(_connection: object, _run_id: str) -> object:
        nonlocal reads
        reads += 1
        return counts(reads)

    async def look() -> str:
        nonlocal seen
        seen += 1
        return "ended" if seen > looks else "running"

    monkeypatch.setattr(standstill, "landscape_work_counts", work)
    return await standstill.follow_run(_app(tmp_path), "run", look, "ended".__eq__, stall_seconds=0.3, poll_seconds=0.01)


def _busy() -> OperationalError:
    return OperationalError("select", {}, Exception("database is locked"))


@pytest.mark.asyncio
async def test_a_run_that_gets_further_is_followed_to_its_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standstill, "_LONGEST_COUNTED_GAP_SECONDS", 0.1)

    def counts(read: int) -> object:
        time.sleep(0.02)
        return read

    assert await _follow(tmp_path, monkeypatch, counts, looks=40) == "ended"


@pytest.mark.asyncio
async def test_a_standing_run_is_reported_beside_a_store_that_is_busy_now_and_then(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def counts(read: int) -> object:
        if read % 2:
            raise _busy()
        return "unchanged"

    with pytest.raises(pytest.fail.Exception, match="no progress"):
        await _follow(tmp_path, monkeypatch, counts, looks=2_000)


@pytest.mark.asyncio
async def test_a_standstill_of_the_whole_process_is_not_held_against_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standstill, "_LONGEST_COUNTED_GAP_SECONDS", 0.05)

    def counts(read: int) -> object:
        if read == 3:
            time.sleep(1)
        return "unchanged"

    assert await _follow(tmp_path, monkeypatch, counts, looks=5) == "ended"
