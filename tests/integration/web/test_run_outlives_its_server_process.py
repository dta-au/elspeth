"""A run that the web service started is continued by the next server process.

The first server is a process of its own: the real application, routes,
execution service and engine. It dies inside the engine, with the input read
and the run RUNNING in both stores. The next application starts on the same
stores and its own recovery pass takes the run over. Time is not waited for:
the deadlines that the dead process left behind are moved into the past.
So this does not show how long the next server really waits for them.
"""

from __future__ import annotations

import asyncio
import csv
import multiprocessing
import os
from datetime import UTC, datetime, timedelta
from multiprocessing.connection import Connection as Pipe
from pathlib import Path

import pytest
from asgi_lifespan import LifespanManager
from sqlalchemy import Engine, select, update

from elspeth.contracts.enums import RunStatus
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import run_coordination_table, run_start_admissions_table, run_workers_table
from elspeth.core.landscape.schema import runs_table as audit_runs_table
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.web.app import create_app
from elspeth.web.config import WebSettings
from elspeth.web.sessions.models import runs_table, session_operation_fences_table, web_instances_table
from tests.integration.web.test_execute_terminal_write_held import _bounded, _run_with_a_held_write

_DIED = 75


def _deployment(root: Path) -> ActivationTarget:
    return ActivationTarget(root / "control" / "record", "web", 1)


def _serve_a_run_and_die(root: Path, report: Pipe) -> None:
    async def serve() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _run_with_a_held_write(
                root / "data", monkeypatch, hold="progress event", deployment=_deployment(root), snapshot_for_resume=True
            ) as run:
                report.send((run.run_id, run.settings, run.output_file))
                report.close()
                # No cleanup runs: no lease, seat or worker registration is given back.
                os._exit(_DIED)

    asyncio.run(serve())


def _the_dead_servers_deadlines_pass(sessions: Engine, audit: Engine) -> None:
    past = datetime.now(UTC) - timedelta(minutes=5)
    with sessions.begin() as conn:
        conn.execute(update(session_operation_fences_table).values(lease_expires_at=past))
        conn.execute(update(web_instances_table).values(lease_expires_at=past))
    with audit.begin() as conn:
        conn.execute(update(run_coordination_table).values(leader_heartbeat_expires_at=past))
        conn.execute(update(run_workers_table).values(heartbeat_expires_at=past))


@pytest.mark.integration
@_bounded
async def test_a_run_whose_server_process_died_is_continued_by_the_next_one(tmp_path: Path) -> None:
    (tmp_path / "control").mkdir(mode=0o700)
    (tmp_path / "data").mkdir(mode=0o700)
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    server = context.Process(target=_serve_a_run_and_die, args=(tmp_path, sender))
    server.start()
    sender.close()
    try:
        run_id, settings, output_file = await asyncio.to_thread(receiver.recv)
        await asyncio.to_thread(server.join, 30)
        assert server.exitcode == _DIED
    finally:
        if server.is_alive():
            server.kill()
            server.join(10)
    assert type(settings) is WebSettings
    assert not output_file.exists()

    with _deployment(tmp_path).launch() as active:
        active.verify_existing(landscape_url=settings.get_landscape_url())
        app = create_app(settings=settings)
        sessions = app.state.session_engine
        with LandscapeDB.from_url(settings.get_landscape_url(), create_tables=False) as audit:

            def recorded() -> dict[str, object]:
                with sessions.connect() as conn:
                    page = conn.execute(select(runs_table).where(runs_table.c.id == run_id)).one()
                with audit.engine.connect() as conn:
                    status = conn.execute(select(audit_runs_table.c.status).where(audit_runs_table.c.run_id == run_id)).scalar_one()
                return {"page": page.status, "recovery required": page.recovery_required_reason, "audit": status}

            left = {"page": "running", "recovery required": None, "audit": RunStatus.RUNNING.value}
            assert recorded() == left
            with audit.engine.connect() as conn:
                # The start permit is what makes this a run of the service.
                assert conn.execute(select(run_start_admissions_table.c.run_id)).scalars().all() == [run_id]
            _the_dead_servers_deadlines_pass(sessions, audit.engine)

            async with LifespanManager(app, startup_timeout=60, shutdown_timeout=60):
                # No pass is driven from here: the application makes it.
                deadline = asyncio.get_running_loop().time() + 30
                while recorded() == left or run_id in app.state.execution_service.get_live_run_ids():
                    assert asyncio.get_running_loop().time() < deadline, "no pass took the run"
                    await asyncio.sleep(0.05)
                assert recorded() == {"page": "completed", "recovery required": None, "audit": RunStatus.COMPLETED.value}
    with output_file.open(newline="") as handle:
        assert [row["id"] for row in csv.DictReader(handle)] == ["1", "2", "3"]
