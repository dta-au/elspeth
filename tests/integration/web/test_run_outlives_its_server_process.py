"""A run that the web service started is brought to its end by the next server process.

The first server is a process of its own: the real application, routes,
execution service and engine. It dies inside the engine, with the input read
and the run RUNNING in both stores, or after the run has completed and before
its outputs are finalised. The next application starts on the same stores and
its own recovery passes do the rest. Time is not waited for: the deadlines that
the dead process left behind are moved. So this does not show how long the next
server really waits for them.
"""

from __future__ import annotations

import asyncio
import csv
import multiprocessing
import os
from datetime import UTC, datetime, timedelta
from multiprocessing.connection import Connection as Pipe
from pathlib import Path
from typing import Any, Literal

import pytest
from asgi_lifespan import LifespanManager
from sqlalchemy import Connection, Engine, select, update

from elspeth.contracts.enums import RunStatus
from elspeth.core.landscape import LandscapeDB
from elspeth.core.landscape.schema import run_coordination_table, run_start_admissions_table, run_workers_table
from elspeth.core.landscape.schema import runs_table as audit_runs_table
from elspeth.core.payload_ledger.activation import ActivationTarget
from elspeth.web import app as app_module
from elspeth.web.app import create_app
from elspeth.web.config import WebSettings
from elspeth.web.sessions.models import run_events_table, runs_table, session_operation_fences_table, web_instances_table
from tests.integration.web.test_execute_terminal_write_held import _bounded, _run_with_a_held_write

_DIED = 75


def _deployment(root: Path) -> ActivationTarget:
    return ActivationTarget(root / "control" / "record", "web", 1)


def _serve_a_run_and_die(root: Path, dies: Literal["in the engine", "before its outputs are finalised"], report: Pipe) -> None:
    async def die(*_args: Any, **_options: Any) -> None:
        # No cleanup runs: no lease, seat or worker registration is given back.
        os._exit(_DIED)

    async def serve() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            async with _run_with_a_held_write(
                root / "data", monkeypatch, hold="progress event", deployment=_deployment(root), snapshot_for_resume=True
            ) as run:
                report.send((run.run_id, run.settings, run.output_file))
                report.close()
                if dies == "in the engine":
                    await die()
                monkeypatch.setattr(run.app.state.blob_service, "finalize_run_output_blobs", die)
                run.release.set()
                await asyncio.Event().wait()

    asyncio.run(serve())


def _the_dead_servers_deadlines_are(at: timedelta, sessions: Engine, audit: Engine) -> None:
    deadline = datetime.now(UTC) + at
    with sessions.begin() as conn:
        conn.execute(update(session_operation_fences_table).values(lease_expires_at=deadline))
        conn.execute(update(web_instances_table).where(web_instances_table.c.instance_id == _owner(conn)).values(lease_expires_at=deadline))
    with audit.begin() as conn:
        # A run that has ended has given its seat back, and an empty seat has no deadline.
        held = run_coordination_table.c.leader_worker_id.is_not(None)
        conn.execute(update(run_coordination_table).where(held).values(leader_heartbeat_expires_at=deadline))
        conn.execute(update(run_workers_table).values(heartbeat_expires_at=deadline))


def _owner(sessions: Connection) -> str:
    return str(sessions.execute(select(runs_table.c.owner_instance_id)).scalar_one())


_PASSED, _AHEAD = timedelta(minutes=-5), timedelta(minutes=5)


async def _run_of_a_dead_server(
    root: Path, dies: Literal["in the engine", "before its outputs are finalised"]
) -> tuple[str, WebSettings, Path]:
    (root / "control").mkdir(mode=0o700)
    (root / "data").mkdir(mode=0o700)
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    server = context.Process(target=_serve_a_run_and_die, args=(root, dies, sender))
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
    return run_id, settings, output_file


def _recorded(sessions: Engine, audit: Engine, run_id: str) -> dict[str, object]:
    with sessions.connect() as conn:
        page = conn.execute(select(runs_table).where(runs_table.c.id == run_id)).one()
        last_events = conn.execute(
            select(run_events_table.c.event_type).where(
                run_events_table.c.run_id == run_id, run_events_table.c.event_type.in_(("completed", "failed", "cancelled"))
            )
        ).scalars()
        shown = {"page": page.status, "closed": page.saga_state == "terminal", "last events": list(last_events)}
    with audit.connect() as conn:
        status = conn.execute(select(audit_runs_table.c.status).where(audit_runs_table.c.run_id == run_id)).scalar_one()
    return {**shown, "recovery required": page.recovery_required_reason, "audit": status}


_STILL_RUNNING = {"page": "running", "closed": False, "last events": [], "recovery required": None, "audit": RunStatus.RUNNING.value}
_COMPLETED = {
    "page": "completed",
    "closed": True,
    "last events": ["completed"],
    "recovery required": None,
    "audit": RunStatus.COMPLETED.value,
}


@pytest.mark.integration
@pytest.mark.parametrize(
    ("dies", "left", "counts_as_alive"),
    [
        ("in the engine", _STILL_RUNNING, False),
        ("in the engine", _STILL_RUNNING, True),
        ("before its outputs are finalised", {**_COMPLETED, "closed": False, "last events": []}, False),
    ],
    ids=["dies in the engine", "still counts as alive when the next one starts", "dies before the outputs are finalised"],
)
@_bounded
async def test_a_run_whose_server_process_died_is_brought_to_its_end_by_the_next_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dies: Literal["in the engine", "before its outputs are finalised"],
    left: dict[str, object],
    counts_as_alive: bool,
) -> None:
    run_id, settings, output_file = await _run_of_a_dead_server(tmp_path, dies)
    monkeypatch.setattr(app_module, "_EARLY_PASS_RETRY_SECONDS", 15.0)
    with _deployment(tmp_path).launch() as active:
        active.verify_existing(landscape_url=settings.get_landscape_url())
        app = create_app(settings=settings)
        sessions = app.state.session_engine
        with LandscapeDB.from_url(settings.get_landscape_url(), create_tables=False) as audit:

            def recorded() -> dict[str, object]:
                return _recorded(sessions, audit.engine, run_id)

            assert recorded() == left
            with audit.engine.connect() as conn:
                # The start permit is what makes this a run of the service.
                assert conn.execute(select(run_start_admissions_table.c.run_id)).scalars().all() == [run_id]
                # Only a run that died inside the engine leaves a deadline of its seat behind.
                seat = conn.execute(select(run_coordination_table.c.leader_worker_id)).scalar_one()
                assert (seat is not None) == (dies == "in the engine")
            _the_dead_servers_deadlines_are(_AHEAD if counts_as_alive else _PASSED, sessions, audit.engine)

            async with LifespanManager(app, startup_timeout=60, shutdown_timeout=60):
                if counts_as_alive:
                    # The pass at start-up has left the run to its owner.
                    assert recorded() == left
                    assert run_id not in app.state.execution_service.get_live_run_ids()
                    _the_dead_servers_deadlines_are(_PASSED, sessions, audit.engine)
                # No pass is driven from here, and the periodic one is minutes away: the application makes it.
                deadline = asyncio.get_running_loop().time() + 60
                while recorded() != _COMPLETED or run_id in app.state.execution_service.get_live_run_ids():
                    assert asyncio.get_running_loop().time() < deadline, f"no pass brought the run to its end: {recorded()}"
                    await asyncio.sleep(0.05)
    with output_file.open(newline="") as handle:
        assert [row["id"] for row in csv.DictReader(handle)] == ["1", "2", "3"]
