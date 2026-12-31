"""A run whose session lease ran out while its server lives, and a run whose server came back under the same instance id (PostgreSQL).

On PostgreSQL nothing may take over the lease row of a server that lives. Two
real runs, admitted through ``/execute`` by a production app, leave such a row:

- the session database is away for longer than the run's lease, and the server
  goes on;
- the server is killed, and a new process starts under the same pinned
  instance id, whose membership makes the dead process's row a living server's.

In both the server's own recovery pass releases the row first and then finds
the run as any other candidate: the run is closed once, every row is written
once, and the next start in the session is served. Nothing is restarted for it.

Leases, memberships and engine seats run out at their real deadlines in the
databases' own time; nothing is put into the past here. Only this file's own
child processes are signalled.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, make_url, select
from tests.fixtures.identities import grant_test_pipeline_user
from tests.fixtures.process_watchdog import OwnedTestProcessWatchdog
from tests.helpers.composer_pg_http import pg_http_settings
from tests.helpers.process_diagnostics import ProcessDiagnostics, trace_child_process
from tests.helpers.tcp_relay import TcpRelay
from tests.integration.web.conftest import _save_composition_state_with_compose_authority
from tests.testcontainer.web.test_cross_process_run_reconciliation_postgres import _close_owned_recovery_process, recovery_databases
from tests.testcontainer.web.test_web_recovery_dead_owner_seat_postgres import (
    _CHILD_BOUND_SECONDS,
    _FAKE_PROVIDER_KEY,
    _INPUT_CSV,
    _PASSWORD,
    _USERNAME,
    _bootstrap_schemas,
    _composition,
    _landscape_snapshot,
    _prepare_data_dir,
    _settle,
    _web_snapshot,
)

from elspeth.contracts.enums import RunStatus
from elspeth.engine.orchestrator.sink_flush import SinkFlushCoordinator
from elspeth.web.app import create_app
from elspeth.web.auth.local import LocalAuthProvider
from elspeth.web.config import WebSettings
from elspeth.web.execution.recovery import RunRecoveryCoordinator
from elspeth.web.execution.service import ExecutionServiceImpl
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import session_operation_fences_table, web_instances_table

pytestmark = [pytest.mark.testcontainer, pytest.mark.timing_sensitive]
__all__ = ["recovery_databases"]

# The shortest interval between two periodic recovery passes that the setting allows; a deployment's default is 300 s.
_PASS_INTERVAL_SECONDS = 30
_BEING_RECOVERED = "The last run in this session was interrupted and is being recovered. Try again shortly."
# How long the server that came back is given to pick the run up. What decides it is the dead process's engine seat
# (80 s) and the next periodic pass after that; measured at about 100 s after the join with a pass every 30 s.
_PICKED_UP_WITHIN_SECONDS = 240
_WRITTEN_ONCE = _INPUT_CSV.decode().replace("\n", "\r\n")


def _settings(session_url: str, landscape_url: str, data_dir: Path, *, instance_id: str | None = None) -> WebSettings:
    return pg_http_settings(session_url, landscape_url, data_dir).model_copy(
        update={"instance_id": instance_id, "orphan_run_check_interval_seconds": _PASS_INTERVAL_SECONDS}
    )


async def _admit_a_run(app: Any, client: AsyncClient, data_dir: Path) -> dict[str, Any]:
    """A user, a session with a saved CSV passthrough, and one run of it admitted through ``/execute``."""
    provider = app.state.auth_provider
    assert isinstance(provider, LocalAuthProvider)
    provider.create_user(_USERNAME, _PASSWORD, "Lease Ran Out Owner")
    token = await provider.login(_USERNAME, _PASSWORD)
    principal = await provider.authenticate(token)
    with app.state.session_engine.begin() as connection:
        grant_test_pipeline_user(connection, identity_id=principal.user_id)
    headers = {"Authorization": f"Bearer {token}"}
    created = await client.post("/api/sessions", headers=headers, json={"title": "lease ran out"})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    input_dir = data_dir / "blobs" / session_id
    input_dir.mkdir(parents=True, mode=0o700)
    input_path = input_dir / "input.csv"
    input_path.write_bytes(_INPUT_CSV)
    output_path = data_dir / "outputs" / session_id / "result.csv"
    await _save_composition_state_with_compose_authority(
        app.state.session_service,
        UUID(session_id),
        _composition(input_path, output_path),
        provenance="session_seed",
    )
    started = await client.post(f"/api/sessions/{session_id}/execute", headers=headers)
    assert started.status_code == 202, started.text
    return {"headers": headers, "session_id": session_id, "run_id": started.json()["run_id"], "output_path": str(output_path)}


def _read(session_url: str, statement: Any) -> dict[str, Any] | None:
    engine = create_session_engine(session_url)
    try:
        with engine.connect() as connection:
            row = connection.execute(statement).mappings().one_or_none()
            return None if row is None else dict(row)
    finally:
        engine.dispose()


def _lease_row(session_url: str, session_id: str) -> dict[str, Any]:
    row = _read(session_url, select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == session_id))
    assert row is not None
    return row


def _same_lease(row: dict[str, Any], other: dict[str, Any]) -> bool:
    return all(row[name] == other[name] for name in ("operation_id", "lease_token", "operation_epoch", "owner_instance_id"))


async def _until(reached: Callable[[], bool], *, seconds: float) -> float | None:
    """How long it took until ``reached``; None when the bound came first."""
    loop = asyncio.get_running_loop()
    began = loop.time()
    while loop.time() - began < seconds:
        if await asyncio.to_thread(reached):
            return loop.time() - began
        await asyncio.sleep(0.2)
    return None


async def _the_next_start(client: AsyncClient, session_url: str, session_id: str, headers: dict[str, str], seen: dict[str, Any]) -> Any:
    """A start in the session once its lease is free: the pass that closed the run releases the lease a moment after the run's end."""
    seen["its session is free after"] = await _until(lambda: _lease_row(session_url, session_id)["released_at"] is not None, seconds=60)
    again = await client.post(f"/api/sessions/{session_id}/execute", headers=headers)
    seen["the next start"] = (again.status_code, None if again.status_code == 202 else again.json()["detail"])
    return again


def _closed(session_url: str, run_id: str) -> bool:
    return _web_snapshot(session_url, run_id)["saga_state"] == "terminal"


@pytest.mark.timeout(540, method="thread")
def test_a_run_whose_lease_ran_out_in_an_outage_is_closed_once_and_its_session_is_free_again_without_a_restart(
    recovery_databases: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The session database is away for longer than the run's lease, twice; the server lives through both.

    First the worker stays in its call. The store is back and a recovery pass
    comes: the run's lease has run out, and it is not released from under the
    worker, the run is not continued in a second worker, and a start in the
    session is told that the run is being recovered. Then the store goes away
    again, the worker leaves the run and its lease is closed with nothing
    answered. The store comes back: the next periodic pass releases the row
    and closes the run, once, and the next start in the session is served.
    """
    session_url, landscape_url = recovery_databases
    _bootstrap_schemas(session_url, landscape_url)
    _prepare_data_dir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", _FAKE_PROVIDER_KEY)
    in_its_call, let_go = threading.Event(), threading.Event()
    flush = SinkFlushCoordinator.flush_and_write_sinks

    def held_flush(self: SinkFlushCoordinator, *args: Any, **kwargs: Any) -> Any:
        # The first run's worker waits here, with every row processed and nothing written to the sink yet.
        if not in_its_call.is_set():
            in_its_call.set()
            let_go.wait()
        return flush(self, *args, **kwargs)

    passes: list[bool] = []
    recover = RunRecoveryCoordinator.recover

    async def counted_pass(self: RunRecoveryCoordinator, *, early: bool = False) -> frozenset[str]:
        try:
            return await recover(self, early=early)
        finally:
            passes.append(early)

    continued: list[str] = []
    recover_run = ExecutionServiceImpl.recover_run

    async def counted_continuation(self: ExecutionServiceImpl, run: Any, *args: Any, **kwargs: Any) -> bool:
        continued.append(str(run.id))
        return await recover_run(self, run, *args, **kwargs)

    monkeypatch.setattr(SinkFlushCoordinator, "flush_and_write_sinks", held_flush)
    monkeypatch.setattr(RunRecoveryCoordinator, "recover", counted_pass)
    monkeypatch.setattr(ExecutionServiceImpl, "recover_run", counted_continuation)
    seen: dict[str, Any] = {}

    async def scenario(relay: TcpRelay) -> None:
        through_the_relay = make_url(session_url).set(host="127.0.0.1", port=relay.port).render_as_string(hide_password=False)
        app = create_app(settings=_settings(through_the_relay, landscape_url, tmp_path), process_watchdog_factory=OwnedTestProcessWatchdog)
        async with app.router.lifespan_context(app):
            service = app.state.execution_service
            registry = service.execution_lease_release_registry
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
                try:
                    admitted = await _admit_a_run(app, client, tmp_path)
                    headers, session_id, run_id = admitted["headers"], admitted["session_id"], admitted["run_id"]
                    seen["run"] = run_id
                    assert await asyncio.to_thread(in_its_call.wait, _CHILD_BOUND_SECONDS), "the run never reached its sink write"
                    (obligation,) = [held for held in registry._pending.values() if str(held.session_id) == session_id]
                    lease = obligation.lease
                    held_row = await asyncio.to_thread(_lease_row, session_url, session_id)

                    relay.cut()
                    try:
                        seen["lease ran out after"] = await _until(lambda: (lease.seconds_left() or 0.0) <= 0.0, seconds=90)
                    finally:
                        relay.restore()
                    # The store is back, and the lease has run out in its time as well. The server's own
                    # membership, which the outage let run out too, is renewed by its next heartbeat; until
                    # then the lease row counts as a dead server's and a start may take it.
                    await asyncio.sleep(3.0)
                    member = app.state.session_service.session_operation_owner_instance_id
                    seen["a member again"] = (
                        await _until(lambda: not _member_lease_has_run_out(session_url, member), seconds=60) is not None
                    )
                    before = len(passes)
                    service._early_recovery_passes.request(run_id)
                    seen["a pass came"] = await _until(lambda: len(passes) > before, seconds=60) is not None
                    row = await asyncio.to_thread(_lease_row, session_url, session_id)
                    start = await client.post(f"/api/sessions/{session_id}/execute", headers=headers)
                    seen["while the worker is in its call"] = {
                        "its lease row": "held" if row["released_at"] is None and _same_lease(row, held_row) else "changed",
                        "the worker lives": run_id in service.get_live_run_ids(),
                        "the run": (await asyncio.to_thread(_web_snapshot, session_url, run_id))["status"],
                        "continued in another worker": list(continued),
                        "a start in the session": (start.status_code, start.json()["detail"]),
                    }

                    relay.cut()
                    try:
                        let_go.set()
                        seen["the worker left"] = await _until(lambda: run_id not in service.get_live_run_ids(), seconds=120) is not None
                        seen["its lease was closed"] = await _until(lambda: obligation.retired, seconds=60) is not None
                        seen["let go"] = obligation.given_up
                    finally:
                        relay.restore()
                    left = await asyncio.to_thread(_lease_row, session_url, session_id)
                    seen["left behind"] = {
                        "its lease row": "held" if left["released_at"] is None and _same_lease(left, held_row) else "changed",
                        "the run": (await asyncio.to_thread(_web_snapshot, session_url, run_id))["status"],
                    }
                    # Nothing is asked for from here on: the server's own periodic pass comes.
                    seen["closed after"] = await _until(lambda: _closed(session_url, run_id), seconds=_PASS_INTERVAL_SECONDS + 150)
                    if seen["closed after"] is not None:
                        seen["settled"] = await _settle(app, session_url, [run_id])
                        seen["recorded"] = [type(failure).__name__ for failure in registry._failures]
                        seen["the server stops"] = app.state.instance_draining.is_set()
                        again = await _the_next_start(client, session_url, session_id, headers, seen)
                        if again.status_code == 202:
                            new_run_id = again.json()["run_id"]
                            await _settle(app, session_url, [new_run_id])
                            new_run = await asyncio.to_thread(_web_snapshot, session_url, new_run_id)
                            seen["the next run"] = (new_run["status"], new_run["saga_state"])
                    seen["web"] = await asyncio.to_thread(_web_snapshot, session_url, run_id)
                    seen["landscape"] = await asyncio.to_thread(_landscape_snapshot, landscape_url, run_id)
                    seen["output"] = Path(admitted["output_path"]).read_bytes().decode() if Path(admitted["output_path"]).exists() else None
                finally:
                    # Whatever failed above, no worker stays in its call when the application stops.
                    relay.restore()
                    let_go.set()

    server = make_url(session_url)
    assert server.host is not None and server.port is not None
    with TcpRelay(server.host, server.port) as relay:
        asyncio.run(scenario(relay))

    if seen.get("closed after") is not None:
        print(
            f"MEASURED: lease ran out {seen['lease ran out after']:.1f} s after the store went away; "
            f"run closed {seen['closed after']:.1f} s after the store came back (periodic pass every {_PASS_INTERVAL_SECONDS} s)"
        )
    assert seen["lease ran out after"] is not None, "the lease never ran out"
    assert seen["a pass came"]
    assert seen["while the worker is in its call"] == {
        "its lease row": "held",
        "the worker lives": True,
        "the run": "running",
        "continued in another worker": [],
        "a start in the session": (409, _BEING_RECOVERED),
    }
    assert seen["a member again"], "the server's membership was not renewed after the outage"
    assert seen["the worker left"] and seen["its lease was closed"]
    assert seen["left behind"] == {"its lease row": "held", "the run": "running"}
    assert seen["closed after"] is not None, "no recovery pass closed the run"
    assert seen["settled"]["still_live_at_bound"] == [] and seen["settled"]["saga_open_at_bound"] == []
    assert seen["recorded"] == []
    assert not seen["the server stops"]
    # Closed once: one terminal event, every row once, and at most one continuation, after the first worker had left.
    assert (seen["web"]["status"], seen["web"]["saga_state"]) == ("completed", "terminal")
    assert [event for event in seen["web"]["events"] if event in {"completed", "failed", "cancelled"}] == ["completed"]
    assert (seen["web"]["rows_processed"], seen["web"]["rows_succeeded"]) == (2, 2)
    assert seen["landscape"]["landscape_status"] == RunStatus.COMPLETED.value
    assert seen["landscape"]["source_rows"] == 2
    assert seen["output"] == _WRITTEN_ONCE
    assert continued in ([], [seen["run"]])
    assert seen["its session is free after"] is not None, "the session's lease was not released after the run's end"
    assert seen["the next start"] == (202, None)
    assert seen["the next run"] == ("completed", "terminal")


# ---- the server that comes back under the same instance id -------------------------------------


def _pinned_owner_process(
    session_url: str, landscape_url: str, data_dir: str, instance_id: str, sender: Connection, diagnostic_path: str
) -> None:
    """Admit a real run under a pinned instance id, hold it before its sink write, report, and wait to be killed."""
    with trace_child_process(diagnostic_path) as phase:
        asyncio.run(_pinned_owner(session_url, landscape_url, Path(data_dir), instance_id, sender, phase))


async def _pinned_owner(session_url: str, landscape_url: str, data_dir: Path, instance_id: str, sender: Connection, phase: Any) -> None:
    reached_sink_write = threading.Event()
    never = threading.Event()

    def held_flush(self: SinkFlushCoordinator, *args: Any, **kwargs: Any) -> Any:
        reached_sink_write.set()
        never.wait()
        raise AssertionError("the owner process was expected to be killed while its run was held")

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPENAI_API_KEY", _FAKE_PROVIDER_KEY)
        patch.setattr(SinkFlushCoordinator, "flush_and_write_sinks", held_flush)
        app = create_app(
            settings=_settings(session_url, landscape_url, data_dir, instance_id=instance_id),
            process_watchdog_factory=OwnedTestProcessWatchdog,
        )
        async with app.router.lifespan_context(app):
            phase("app started")
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
                admitted = await _admit_a_run(app, client, data_dir)
                phase(f"run {admitted['run_id']} admitted")
                assert await asyncio.to_thread(reached_sink_write.wait, _CHILD_BOUND_SECONDS), "the run never reached its sink write"
                phase("run held before its sink write")
                sender.send(
                    {
                        "run_id": admitted["run_id"],
                        "session_id": admitted["session_id"],
                        "owner": app.state.session_service.session_operation_owner_instance_id,
                        "output_path": admitted["output_path"],
                    }
                )
                # Held here until the parent kills this process.
                await asyncio.Event().wait()


def _restart_at_once_process(
    session_url: str, landscape_url: str, data_dir: str, instance_id: str, sender: Connection, diagnostic_path: str
) -> None:
    """Start a server under the instance id and report how its start-up ended."""
    with trace_child_process(diagnostic_path) as phase:
        asyncio.run(_restart_at_once(session_url, landscape_url, Path(data_dir), instance_id, sender, phase))


async def _restart_at_once(session_url: str, landscape_url: str, data_dir: Path, instance_id: str, sender: Connection, phase: Any) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPENAI_API_KEY", _FAKE_PROVIDER_KEY)
        app = create_app(
            settings=_settings(session_url, landscape_url, data_dir, instance_id=instance_id),
            process_watchdog_factory=OwnedTestProcessWatchdog,
        )
        try:
            async with app.router.lifespan_context(app):
                phase("app started")
                sender.send("started")
        except Exception as refused:
            phase(f"start-up ended with {type(refused).__name__}")
            sender.send(type(refused).__name__)


def _in_a_child(target: Any, *args: Any, kill_when_reported: bool) -> Any:
    """Run ``target`` in a spawned process until it reports; then kill it with SIGKILL, or let it end by itself."""
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    diagnostics = ProcessDiagnostics()
    process = context.Process(target=target, args=(*args, sender, diagnostics.path))
    try:
        process.start()
        sender.close()
        if not receiver.poll(_CHILD_BOUND_SECONDS):
            raise AssertionError(f"the child process did not report\n{diagnostics.snapshot(process)}")
        try:
            reported = receiver.recv()
        except EOFError as exc:
            raise AssertionError(f"the child process ended before it reported\n{diagnostics.snapshot(process)}") from exc
        if kill_when_reported:
            assert process.is_alive(), diagnostics.snapshot(process)
            pid = process.pid
            assert pid is not None
            os.kill(pid, signal.SIGKILL)
            process.join(timeout=30)
            assert process.exitcode == -signal.SIGKILL, diagnostics.snapshot(process)
        else:
            process.join(timeout=_CHILD_BOUND_SECONDS)
            assert process.exitcode == 0, diagnostics.snapshot(process)
        return reported
    finally:
        _close_owned_recovery_process(process, (receiver, sender), diagnostics, sys.exc_info()[1])


def _member_lease_has_run_out(session_url: str, instance_id: str) -> bool:
    engine = create_session_engine(session_url)
    try:
        with engine.connect() as connection:
            return (
                connection.execute(
                    select(web_instances_table.c.instance_id).where(
                        web_instances_table.c.instance_id == instance_id,
                        web_instances_table.c.lease_expires_at <= func.clock_timestamp(),
                    )
                ).first()
                is not None
            )
    finally:
        engine.dispose()


@pytest.mark.timeout(540, method="thread")
def test_a_run_of_a_killed_server_is_picked_up_by_the_server_that_comes_back_under_the_same_instance_id(
    recovery_databases: tuple[str, str], tmp_path: Path
) -> None:
    """A pinned instance id, a hard kill in the middle of a run, and a restart under the same id.

    A restart at once ends at start-up: the id is still held by the dead
    process's membership, and the platform starts the server again. Once that
    membership has run out the server starts, and its own membership makes the
    dead process's lease row a living server's. Its recovery pass releases
    that row, picks the run up and completes it: every row once.

    The run is picked up by a periodic pass here, after the dead process's
    engine seat has lapsed. With an early second pass it should be within
    about 100 s of the kill.
    """
    session_url, landscape_url = recovery_databases
    _bootstrap_schemas(session_url, landscape_url)
    _prepare_data_dir(tmp_path)
    pinned = "pinned-web-instance"
    arguments = (session_url, landscape_url, str(tmp_path), pinned)
    held = _in_a_child(_pinned_owner_process, *arguments, kill_when_reported=True)
    killed_at = time.monotonic()
    run_id, session_id = held["run_id"], held["session_id"]
    seen: dict[str, Any] = {
        "the owner's id": held["owner"],
        "the run at the kill": _web_snapshot(session_url, run_id)["status"],
        "a restart at once": _in_a_child(_restart_at_once_process, *arguments, kill_when_reported=False),
    }
    deadline = time.monotonic() + 90
    while not _member_lease_has_run_out(session_url, pinned) and time.monotonic() < deadline:
        time.sleep(0.5)
    seen["the dead member's lease ran out after"] = time.monotonic() - killed_at

    async def restarted() -> None:
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("OPENAI_API_KEY", _FAKE_PROVIDER_KEY)
            app = create_app(
                settings=_settings(session_url, landscape_url, tmp_path, instance_id=pinned),
                process_watchdog_factory=OwnedTestProcessWatchdog,
            )
            async with app.router.lifespan_context(app):
                joined_at = time.monotonic()
                seen["the new server's id"] = app.state.session_service.session_operation_owner_instance_id
                closed = await _until(lambda: _closed(session_url, run_id), seconds=_PICKED_UP_WITHIN_SECONDS)
                seen["completed after the join"] = closed
                seen["completed after the kill"] = None if closed is None else time.monotonic() - killed_at
                seen["joined after the kill"] = joined_at - killed_at
                if closed is None:
                    return
                seen["settled"] = await _settle(app, session_url, [run_id])
                provider = app.state.auth_provider
                assert isinstance(provider, LocalAuthProvider)
                token = await provider.login(_USERNAME, _PASSWORD)
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
                    again = await _the_next_start(client, session_url, session_id, {"Authorization": f"Bearer {token}"}, seen)
                    if again.status_code == 202:
                        new_run_id = again.json()["run_id"]
                        await _settle(app, session_url, [new_run_id])
                        new_run = await asyncio.to_thread(_web_snapshot, session_url, new_run_id)
                        seen["the next run"] = (new_run["status"], new_run["saga_state"])

    asyncio.run(restarted())
    web = _web_snapshot(session_url, run_id)
    landscape = _landscape_snapshot(landscape_url, run_id)
    output_path = Path(held["output_path"])

    if seen["completed after the kill"] is not None:
        print(
            f"MEASURED: member lease ran out {seen["the dead member's lease ran out after"]:.1f} s after the kill; the new server "
            f"joined {seen['joined after the kill']:.1f} s after it; run completed {seen['completed after the kill']:.1f} s after the kill "
            f"({seen['completed after the join']:.1f} s after the join; periodic pass every {_PASS_INTERVAL_SECONDS} s)"
        )
    assert seen["the owner's id"] == pinned and seen["the new server's id"] == pinned
    assert seen["the run at the kill"] == "running"
    assert seen["a restart at once"] == "WebInstanceRegistrationConflict"
    assert seen["completed after the join"] is not None, "the run of the killed server was never picked up"
    assert seen["settled"]["still_live_at_bound"] == [] and seen["settled"]["saga_open_at_bound"] == []
    assert (web["status"], web["saga_state"], web["recovery_required_reason"]) == ("completed", "terminal", None)
    assert [event for event in web["events"] if event in {"completed", "failed", "cancelled"}] == ["completed"]
    assert (web["rows_processed"], web["rows_succeeded"]) == (2, 2)
    assert landscape["landscape_status"] == RunStatus.COMPLETED.value
    # Resumed, not run again: no source row was read a second time, and the held sink output was written once.
    assert landscape["source_rows"] == 2
    assert landscape["seat_row"] == {"leader_worker_id": None, "leader_epoch": 2}
    assert output_path.read_bytes().decode() == _WRITTEN_ONCE
    assert seen["its session is free after"] is not None, "the session's lease was not released after the run's end"
    assert seen["the next start"] == (202, None)
    assert seen["the next run"] == ("completed", "terminal")
