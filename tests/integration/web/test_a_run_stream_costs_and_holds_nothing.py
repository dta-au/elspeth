"""Watching a run costs the same after a day as after a minute, and never holds a stop of the server."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from sqlalchemy import delete, func, insert, make_url, select, update
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.execution import audit_waits, routes
from elspeth.web.execution.run_progress_reader import RepositoryRunProgressReader
from elspeth.web.execution.schemas import CompletedData
from elspeth.web.sessions.models import run_events_table
from tests.helpers.recovered_run_app import pass_often
from tests.helpers.sqlite_steps import sqlite_steps
from tests.integration.web.test_a_stopping_server_leaves_its_runs import _next_server, _output_ids, _stored
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write
from tests.unit.web.execution.test_progress import _accounting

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


def _hold_a_row(monkeypatch: pytest.MonkeyPatch, number: int = 2) -> tuple[threading.Event, threading.Event]:
    process, begun = PassThrough.process, 0
    reached, go_on = threading.Event(), threading.Event()

    def held(self: PassThrough, row: Any, ctx: Any) -> Any:
        nonlocal begun
        begun += 1
        if begun == number:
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
    reached, go_on = _hold_a_row(monkeypatch)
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
    reached, go_on = _hold_a_row(monkeypatch)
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
                    # The first read of a connection also reads the schema.
                    costs[stored] = len(asked), min(sqlite_steps(run.session_engine, read) for _ in range(5))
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


@_bounded
async def test_a_listener_that_began_with_the_newest_events_is_told_at_the_end_that_one_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """The present state is right without the event. The end of the run does not pass over it."""
    reached, go_on = _hold_a_row(monkeypatch)
    try:
        async with _run_with_a_held_write(
            tmp_path / "data", monkeypatch, hold="nothing", deployment=deployment, through_a_transform=True
        ) as run:
            await run.until(reached.is_set)
            reader = RepositoryRunProgressReader(run.session_engine)
            newest = partial(reader.read_newest, identity_id="testuser", run_id=UUID(run.run_id))
            mine = run_events_table.c.run_id == run.run_id

            def put_completed(sequence: int) -> None:
                data = CompletedData(status="completed", accounting=_accounting(), landscape_run_id=run.run_id)
                with run.session_engine.begin() as conn:
                    conn.execute(
                        insert(run_events_table).values(
                            id=str(uuid4()),
                            run_id=run.run_id,
                            timestamp=datetime.now(UTC),
                            sequence=sequence,
                            event_type="completed",
                            data=data.model_dump(mode="json"),
                        )
                    )

            _store_progress_up_to(run, 10)
            put_completed(11)
            assert [record.sequence for record in newest(after_sequence=0) or ()] == [10, 11]
            with run.session_engine.begin() as conn:
                conn.execute(delete(run_events_table).where(mine, run_events_table.c.sequence.in_([5, 11])))
            assert [record.sequence for record in newest(after_sequence=0) or ()] == [9, 10]
            put_completed(11)
            for after in (0, 10):
                with pytest.raises(AuditIntegrityError, match="noncontiguous"):
                    newest(after_sequence=after)
            with run.session_engine.begin() as conn:
                conn.execute(delete(run_events_table).where(mine, run_events_table.c.sequence == 11))
                conn.execute(update(run_events_table).where(mine, run_events_table.c.sequence == 10).values(sequence=5))
            go_on.set()
    finally:
        go_on.set()


@_bounded
async def test_a_page_is_told_since_when_its_run_waits_for_the_audit_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deployment: ActivationTarget
) -> None:
    """Also a page that is opened during the wait, and after a cancel. A run that nobody looks at is not asked about."""
    asked: list[None] = []
    ask = audit_waits.seconds_waited_in_this_process

    def counted(run_id: str) -> float | None:
        asked.append(None)
        return ask(run_id)

    monkeypatch.setattr(audit_waits, "seconds_waited_in_this_process", counted)
    reached, go_on = _hold_a_row(monkeypatch)
    last_reached, last_go_on = _hold_a_row(monkeypatch, 3)

    async def next_waiting(page: ClientConnection) -> datetime | None:
        while True:
            frame = json.loads(await asyncio.wait_for(page.recv(), 30))
            if frame["event_type"] == "waiting":
                assert frame == {"run_id": run.run_id, "event_type": "waiting", "since": frame["since"]}
                return None if frame["since"] is None else datetime.fromisoformat(frame["since"])

    try:
        async with _run_with_a_held_write(
            tmp_path / "data", monkeypatch, hold="nothing", deployment=deployment, through_a_transform=True
        ) as run:
            await run.until(reached.is_set)
            url = make_url(run.settings.get_landscape_url())
            with closing(sqlite3.connect(str(url.database), isolation_level=None)) as other:
                other.execute("BEGIN IMMEDIATE")
                locked = datetime.now(UTC)
                go_on.set()
                await asyncio.sleep(3)
                assert asked == []
                async with _on_a_socket(run) as (_server, _serving, port), await _watch(run, port) as first:
                    since = await next_waiting(first)
                    assert since is not None and abs((since - locked).total_seconds()) < 2
                    other.execute("ROLLBACK")
                    assert await next_waiting(first) is None
                    await run.until(last_reached.is_set)

                    other.execute("BEGIN IMMEDIATE")
                    last_go_on.set()
                    since = await next_waiting(first)
                    assert since is not None and since > locked + timedelta(seconds=3)
                    answer = await run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers)
                    assert answer.status_code == 200, answer.text
                    async with await _watch(run, port) as second:
                        assert json.loads(await asyncio.wait_for(second.recv(), 10))["event_type"] == "progress"
                        assert await next_waiting(second) == since
                    # The wait goes on, and nothing new is said of it.
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(first.recv(), 7)
                    other.execute("ROLLBACK")
                    while json.loads(await asyncio.wait_for(first.recv(), 30))["event_type"] != "cancelled":
                        pass
    finally:
        go_on.set()
        last_go_on.set()
