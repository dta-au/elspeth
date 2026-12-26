"""Watching a run costs the same after a day as after a minute, and never holds a stop of the server."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from sqlalchemy import func, insert, select
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.execution import routes
from elspeth.web.sessions.models import run_events_table
from tests.helpers.recovered_run_app import pass_often
from tests.helpers.sqlite_steps import sqlite_steps
from tests.integration.web.test_a_stopping_server_leaves_its_runs import _next_server, _output_ids, _stored
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write

# Well under the wait of every service manager before it kills.
_SOON = 5.0


@pytest.fixture
def deployment(tmp_path: Path) -> ActivationTarget:
    (tmp_path / "control").mkdir(mode=0o700)
    (tmp_path / "data").mkdir(mode=0o700)
    return ActivationTarget(tmp_path / "control" / "record", "web", 1)


@asynccontextmanager
async def _on_a_socket(run: _HeldRun) -> AsyncIterator[tuple[uvicorn.Server, asyncio.Task[None], int]]:
    server = uvicorn.Server(uvicorn.Config(run.app, host="127.0.0.1", port=0, lifespan="off", log_level="warning"))
    serving = asyncio.create_task(server.serve())
    try:
        await run.until(lambda: server.started)
        yield server, serving, server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = server.force_exit = True
        await asyncio.wait({serving}, timeout=10)


async def _watch(run: _HeldRun, port: int, *, after: int = 0) -> ClientConnection:
    answer = await run.client.post(f"/api/runs/{run.run_id}/ws-ticket", headers=run.headers)
    assert answer.status_code == 200, answer.text
    return await connect(f"ws://127.0.0.1:{port}/ws/runs/{run.run_id}?ticket={answer.json()['ticket']}&after_sequence={after}")


def _hold_the_second_row(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    process, begun = PassThrough.process, 0
    reached, go_on = threading.Event(), threading.Event()

    def held(self: PassThrough, row: Any, ctx: Any) -> Any:
        nonlocal begun
        begun += 1
        if begun == 2:
            reached.set()
            assert go_on.wait(60)
        return process(self, row, ctx)

    monkeypatch.setattr(PassThrough, "process", held)
    return reached, go_on


@pytest.mark.parametrize("tab", ["open", "closed before"])
@_bounded
async def test_a_watched_run_in_a_long_row_does_not_hold_a_stop_of_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget, tab: str
) -> None:
    pass_often(monkeypatch)
    reached, go_on = _hold_the_second_row(monkeypatch)
    try:
        async with _run_with_a_held_write(
            tmp_path / "data", monkeypatch, hold="nothing", deployment=deployment, snapshot_for_resume=True, through_a_transform=True
        ) as run:
            await run.until(reached.is_set)
            async with _on_a_socket(run) as (server, serving, port):
                page = await _watch(run, port)
                assert json.loads(await asyncio.wait_for(page.recv(), 10))["event_type"] == "progress"
                if tab == "closed before":
                    await page.close()
                    await asyncio.sleep(0.5)
                asked = time.monotonic()
                # What the server's handler of SIGTERM sets.
                server.should_exit = True
                await asyncio.wait({serving}, timeout=2 * _SOON)
                assert serving.done() and time.monotonic() - asked < _SOON
                if tab == "open":
                    with pytest.raises(ConnectionClosed):
                        while True:
                            await asyncio.wait_for(page.recv(), 10)
            # The application puts its runs down only now, after the last socket.
            asyncio.get_running_loop().call_later(1.0, go_on.set)
            await run.app_lifetime.aclose()
        async with _next_server(run.settings, deployment) as app:
            assert _stored(app.state.session_engine, run.run_id)[1] in ([], ["completed"])
            await run.until(lambda: _stored(app.state.session_engine, run.run_id) == ("completed", ["completed"]))
        assert _output_ids(run.output_file) == ["1", "2", "3"]
    finally:
        go_on.set()


def _store_progress_up_to(run: _HeldRun, last: int) -> None:
    with run.session_engine.begin() as conn:
        mine = run_events_table.c.run_id == run.run_id
        real = conn.execute(select(run_events_table).where(mine).order_by(run_events_table.c.sequence)).first()
        have = conn.execute(select(func.max(run_events_table.c.sequence)).where(mine)).scalar_one()
        assert real is not None
        conn.execute(
            insert(run_events_table),
            [
                {
                    "id": str(uuid4()),
                    "run_id": run.run_id,
                    "sequence": sequence,
                    "timestamp": datetime.now(UTC),
                    "event_type": "progress",
                    "data": {**real.data, "source_rows_processed": sequence},
                }
                for sequence in range(have + 1, last + 1)
            ],
        )


@_bounded
async def test_a_new_listener_costs_the_same_after_1000_stored_events_as_after_10(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """It gets the present state and not the way there."""
    reached, go_on = _hold_the_second_row(monkeypatch)
    try:
        async with _run_with_a_held_write(
            tmp_path / "data", monkeypatch, hold="nothing", deployment=deployment, through_a_transform=True
        ) as run:
            await run.until(reached.is_set)
            asked: list[None] = []
            authorized = routes._run_stream_authorized

            async def counted(*args: Any) -> bool:
                asked.append(None)
                return await authorized(*args)

            monkeypatch.setattr(routes, "_run_stream_authorized", counted)
            costs: dict[int, tuple[int, int]] = {}
            reader = run.app.state.run_progress_reader
            async with _on_a_socket(run) as (_server, _serving, port):
                for stored in (10, 1000):
                    _store_progress_up_to(run, stored)
                    asked.clear()
                    async with await _watch(run, port) as page:
                        shown = [json.loads(await asyncio.wait_for(page.recv(), 10)) for _ in range(2)]
                    read = partial(reader.read_newest, identity_id="testuser", run_id=UUID(run.run_id), after_sequence=0)
                    # The server's own work uses the engine too, so the smallest of some readings is the read alone.
                    costs[stored] = len(asked), min(sqlite_steps(run.session_engine, read) for _ in range(10))
                    assert [event["event_sequence"] for event in shown] == [stored - 1, stored]
                    assert shown[-1]["data"]["source_rows_processed"] == stored
                # One that has missed 90 events goes on from the present state too, and one that missed none gets none.
                async with await _watch(run, port, after=910) as page:
                    assert json.loads(await asyncio.wait_for(page.recv(), 10))["event_sequence"] == 999
                async with await _watch(run, port, after=1000) as page:
                    go_on.set()
                    assert json.loads(await asyncio.wait_for(page.recv(), 20))["event_sequence"] == 1001
            assert costs[10] == costs[1000]
    finally:
        go_on.set()
