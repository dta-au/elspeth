"""A run whose session store is away past its lease's end is let go by itself.

Through the real routes, execution service, engine and session store. While the
run is in work, no statement of the server gets an answer from its session
store, a plain read included, until after the run's lease has ended. Only the
hold and the store's silence are test-made.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import structlog
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.coordination.lifecycle import SessionOperationLease
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import session_operation_fences_table
from tests.integration.web import test_execute_terminal_write_held as held
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _recover_until_settled, _run_with_a_held_write
from tests.integration.web.test_run_outcome_follows_the_audit_record import _let_the_seat_lapse

_OTHER_SERVER = "another-server"
# Longer than the outage, which lasts until the run's 30 s lease has ended.
_OTHER_LEASE_SECONDS = 120


@pytest.fixture(autouse=True)
def _wait_out_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(held, "_BOUND_SECONDS", 75.0)
    monkeypatch.setattr(held, "_SCENARIO_BOUND_SECONDS", 170.0)


@contextmanager
def _session_store_away(run: _HeldRun) -> Iterator[None]:
    """No statement of the server gets an answer from its session store, on any of its connections."""
    engines = [engine for engine in (run.app.state.session_engine, run.app.state.lease_upkeep_engine) if engine is not None]

    def nobody_answers(*_: Any) -> None:
        # As the driver raises it when another connection holds the store: the code is what the server reads.
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        busy.sqlite_errorname = "SQLITE_BUSY"
        raise OperationalError("session store", {}, busy)

    for engine in engines:
        event.listen(engine, "before_cursor_execute", nobody_answers)
    try:
        yield
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", nobody_answers)


def _fence(run: _HeldRun) -> tuple[str, int, str, bool]:
    """The session's lease row: its operation, its epoch, the server that holds it, and whether it is released."""
    fences = session_operation_fences_table
    with run.session_engine.connect() as connection:
        row = connection.execute(
            select(fences.c.operation_id, fences.c.operation_epoch, fences.c.owner_instance_id, fences.c.released_at).where(
                fences.c.session_id == run.session_id
            )
        ).one()
    return (str(row.operation_id), int(row.operation_epoch), str(row.owner_instance_id), row.released_at is not None)


def _lease_has_ended_in_the_store(run: _HeldRun) -> bool:
    """The store's own word. The server counts its lease as ended up to a second before that."""
    with run.session_engine.connect() as connection:
        ends = connection.scalar(
            select(session_operation_fences_table.c.lease_expires_at).where(session_operation_fences_table.c.session_id == run.session_id)
        )
        assert isinstance(ends, datetime)
        return ends.replace(tzinfo=UTC) <= database_now(connection)


async def _ready_route_on_the_session_store(run: _HeldRun) -> object:
    """The ready route's verdict on the session store alone; its status where it does not judge that store.

    The test's own folders fail another check of that route, so its status says
    nothing here. A server that is stopping answers without that check.
    """
    answer = await run.client.get("/api/ready")
    body = answer.json()
    verdicts = [check["ok"] for check in body["checks"] if check["name"] == "session_db"] if "checks" in body else []
    return verdicts[0] if len(verdicts) == 1 else answer.status_code


async def _let_go_while_the_store_is_away(run: _HeldRun, monkeypatch: pytest.MonkeyPatch, logs: list[Any]) -> dict[str, object]:
    """The store is away from the run's next write until its lease has ended, its worker has left and its lease is closed."""
    service = run.app.state.execution_service
    registry = service.execution_lease_release_registry
    (obligation,) = [held for held in registry._pending.values() if str(held.session_id) == run.session_id]
    lease = obligation.lease
    asked: list[str] = []
    monkeypatch.setattr(service._early_recovery_passes, "request", asked.append)
    with _session_store_away(run):
        run.release.set()
        # The worker tries its write until the lease's own end, then leaves the run, and the lease is closed.
        await run.until(run.thread_has_left_the_run)
        await run.until(lambda: obligation.retired)
        seconds_left = lease.seconds_left()
        return {
            "the lease has ended": seconds_left is not None and seconds_left <= 0.0,
            "the ready route on the session store": await _ready_route_on_the_session_store(run),
            "recorded": [type(failure).__name__ for failure in registry._failures],
            "server stops": run.app.state.instance_draining.is_set(),
            "let go": obligation.given_up,
            "the service's entries": len(service._pipeline_watchers),
            "early passes asked for": list(asked),
            "lines about the lease": [
                (entry["event"], entry.get("at"), entry.get("look"))
                for entry in logs
                if entry["event"] in {"session_operation.execution_lease_given_up", "session_operation.store_look_unanswered"}
            ],
        }


_LET_GO: dict[str, object] = {
    "the lease has ended": True,
    # The server does not call its session store ready while it is away.
    "the ready route on the session store": False,
    "recorded": [],
    "server stops": False,
    "let go": True,
    "the service's entries": 0,
    "early passes asked for": [],
    "lines about the lease": [("session_operation.execution_lease_given_up", "close", "unanswered")],
}


@pytest.mark.integration
@_bounded
async def test_a_run_whose_store_is_away_past_its_leases_end_is_let_go_and_the_server_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is recorded and nothing is released. When the store answers again, the same server works on.

    Another session's lease in the same server lasts longer than the outage: it
    is renewed again afterwards and released as usual. The run that was let go
    is then closed once by the server's own recovery pass.
    """
    closed: dict[str, object] = {}
    afterwards: dict[str, object] = {}
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
            operation = _fence(run)
            sessions = run.app.state.session_service
            registry = run.app.state.execution_service.execution_lease_release_registry
            other_session = await run.client.post("/api/sessions", headers=run.headers, json={"title": "another run"})
            assert other_session.status_code == 201, other_session.text
            other_session_id = UUID(other_session.json()["id"])
            other = await SessionOperationLease.acquire(
                sessions.session_operation_authority,
                session_id=other_session_id,
                operation_kind=SessionOperationKind.EXECUTE,
                owner_instance_id=sessions.session_operation_owner_instance_id,
                lease_seconds=_OTHER_LEASE_SECONDS,
                renew_interval_seconds=2.0,
                execution_obligation=registry.admit(
                    sessions.session_operation_authority,
                    session_id=other_session_id,
                    owner_instance_id=sessions.session_operation_owner_instance_id,
                    lease_seconds=_OTHER_LEASE_SECONDS,
                ),
            )
            try:
                closed = await _let_go_while_the_store_is_away(run, monkeypatch, logs)
                if not closed["server stops"]:
                    # The store answers again: the row is as the run left it, and the server serves the next request.
                    created = await run.client.post("/api/sessions", headers=run.headers, json={"title": "after the outage"})
                    afterwards = {"lease row": _fence(run), "a new session": created.status_code}
                    # The ready route asks the store again, and says so.
                    verdict: object = False
                    for _ in range(100):
                        verdict = await _ready_route_on_the_session_store(run)
                        if verdict is True:
                            break
                        await asyncio.sleep(0.1)
                    afterwards["the ready route on the session store"] = verdict
                    # The other lease outlasted the outage: its next renewal is answered.
                    renewed_before = other._lease_extended_at
                    await run.until(lambda: other._lease_extended_at != renewed_before)
                    afterwards["the other lease's loss"] = other._renewal_error
            finally:
                await other.close()
            afterwards["the other lease"] = str(other.disposition)
            if not closed["server stops"]:
                # The server's own recovery pass closes the run that was let go, once.
                _let_the_seat_lapse(run)
                await _recover_until_settled(run)
                await run.recover()
                afterwards["the run's ends"] = len(run.stored_terminal_events())
                afterwards["recorded"] = [type(failure).__name__ for failure in registry._failures]
                afterwards["server stops"] = run.app.state.instance_draining.is_set()
    assert closed == _LET_GO
    assert afterwards == {
        "lease row": operation,
        "a new session": 201,
        "the ready route on the session store": True,
        "the other lease's loss": None,
        "the other lease": "released",
        "the run's ends": 1,
        "recorded": [],
        "server stops": False,
    }
    assert operation[3] is False


@pytest.mark.integration
@_bounded
async def test_a_run_that_another_server_took_up_while_the_store_was_away_is_not_touched_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store answers again after the lease's end, and another server holds the session by then.

    The first server's own recovery pass then finds the run. It writes nothing
    for it: the lease row stays the other server's, and the run's stored status
    and events are as the outage left them.
    """
    closed: dict[str, object] = {}
    before: dict[str, object] = {}
    after: dict[str, object] = {}
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
            registry = run.app.state.execution_service.execution_lease_release_registry
            closed = await _let_go_while_the_store_is_away(run, monkeypatch, logs)
            if not closed["server stops"]:
                await run.until(lambda: _lease_has_ended_in_the_store(run))
                other_engine = create_session_engine(run.session_engine.url.render_as_string(hide_password=False))
                try:
                    taken = SQLiteLocalSessionOperationAuthority(other_engine).acquire(
                        session_id=UUID(run.session_id),
                        operation_kind=SessionOperationKind.EXECUTE,
                        owner_instance_id=_OTHER_SERVER,
                        lease_seconds=300,
                    )
                finally:
                    other_engine.dispose()

                def stored() -> dict[str, object]:
                    return {
                        "lease row": _fence(run),
                        "run": run.stored_status(),
                        "terminal events": run.stored_terminal_events(),
                        "recorded": [type(failure).__name__ for failure in registry._failures],
                        "server stops": run.app.state.instance_draining.is_set(),
                    }

                before = stored()
                assert before["lease row"] == (taken.fence.operation_id, taken.fence.operation_epoch, _OTHER_SERVER, False)
                # The first server's recovery pass, as its sweep makes it, twice.
                await run.recover()
                await run.recover()
                after = stored()
    assert closed == _LET_GO
    assert before["recorded"] == [] and before["server stops"] is False
    assert after == before
