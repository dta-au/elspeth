"""A run goes on through a session store that does not answer for a while.

Through the real routes, execution service, engine and session store: another
connection holds the session store's write lock while the run needs it, for
longer than the store's own 5 s busy limit.
"""

from __future__ import annotations

import asyncio
import csv
import sqlite3
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import structlog
from sqlalchemy import select

from elspeth.plugins.transforms.passthrough import PassThrough
from elspeth.web.sessions import service as session_service_module
from elspeth.web.sessions.models import quota_provider_attempts_table, session_operation_fences_table
from tests.integration.web import test_execute_terminal_write_held as held
from tests.integration.web.test_execute_terminal_write_held import _bounded, _HeldRun, _run_with_a_held_write
from tests.integration.web.test_run_outcome_follows_the_audit_record import (
    _coordinator,
    _let_the_seat_lapse,
    _started_run_whose_input_is_read,
)


@pytest.fixture(autouse=True)
def _wait_out_the_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(held, "_BOUND_SECONDS", 75.0)
    monkeypatch.setattr(held, "_SCENARIO_BOUND_SECONDS", 170.0)


@contextmanager
def _session_store_held(run: _HeldRun) -> Iterator[None]:
    """Another connection holds the session store's write lock: every write to it gets no answer."""
    database = run.session_engine.url.database
    assert database is not None
    holder = sqlite3.connect(database, isolation_level=None, check_same_thread=False, timeout=30)
    try:
        holder.execute("BEGIN IMMEDIATE")
        yield
    finally:
        holder.close()


def _fence(run: _HeldRun) -> Any:
    fences = session_operation_fences_table
    with run.session_engine.connect() as connection:
        return connection.execute(
            select(fences.c.operation_id, fences.c.operation_epoch, fences.c.released_at).where(fences.c.session_id == run.session_id)
        ).one()


class _ModelCallAdmissions:
    """Makes the ``passthrough`` step admit one model call for each row, on a plugin thread, as an LLM step does.

    The hook is the one the execution service built for this run; only the
    provider call that would follow it is left out. Rows go through until
    ``hold_the_next_row``; that row then waits for ``go_on``, so a test decides
    what the session store is doing by the time its call is admitted. An
    admitted row leaves the step once ``may_finish`` is set.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = threading.Event()
        self.go_on = threading.Event()
        self.go_on.set()
        self.may_finish = threading.Event()
        self.may_finish.set()
        self.asked = 0
        real_process = PassThrough.process

        def process(transform: PassThrough, row: Any, ctx: Any) -> Any:
            self.entered.set()
            assert self.go_on.wait(60)
            self.asked += 1
            with ThreadPoolExecutor(max_workers=1) as plugin_threads:
                plugin_threads.submit(ctx.llm_call_governance.before_call).result()
            assert self.may_finish.wait(60)
            return real_process(transform, row, ctx)

        monkeypatch.setattr(PassThrough, "process", process)

    def hold_the_next_row(self) -> None:
        """Called while the worker waits at the run's held progress event, so no row is in the step."""
        self.go_on.clear()
        self.entered.clear()


def _waits_for_the_store(logs: list[Any]) -> bool:
    return any(entry["event"] == "session_operation_statement_unanswered" for entry in logs)


def _output_ids(run: _HeldRun) -> list[str]:
    with run.output_file.open(newline="") as handle:
        return [row["id"] for row in csv.DictReader(handle)]


@pytest.mark.integration
@_bounded
async def test_a_run_goes_on_after_its_session_store_was_held_past_the_busy_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Twelve seconds: longer than two busy limits, and across one renewal of the 30 s lease."""
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
            operation = _fence(run)
            with _session_store_held(run):
                run.release.set()
                await asyncio.sleep(12)
                assert not run.thread_has_left_the_run()
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: run.stored_terminal_events() != [])

            assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("completed", "completed", ["completed"])
            assert sorted(_output_ids(run)) == ["1", "2", "3"]
            # One owner from start to end: nothing was handed to recovery.
            ended = _fence(run)
            assert (ended.operation_id, ended.operation_epoch) == (operation.operation_id, operation.operation_epoch)
    failures = {"run_worker_failure_left_to_recovery", "run_worker_ended_early", "run_pipeline_failed"}
    assert not [entry for entry in logs if entry["event"] in failures]


@pytest.mark.integration
@pytest.mark.parametrize("record", ["sessions", "audit"])
@_bounded
async def test_an_outage_longer_than_the_lease_ends_it_at_the_leases_own_end_and_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    """The lease lasts 30 s from its last renewal, less 1 s of clock slack; the run keeps trying until then.

    Neither store then holds an end for the run. The audit record stays running,
    and the worker starts no failure handling, only when the engine is told to
    leave a run whose stores did not answer. The lost lease is that run's alone:
    the server goes on, and its next recovery pass finishes the run.
    """
    left_behind: dict[str, dict[str, object]] = {}
    closed: dict[str, object] = {}
    ended: tuple[object, ...] = ()
    async with _started_run_whose_input_is_read(tmp_path, monkeypatch) as run:
        registry = run.app.state.execution_service.execution_lease_release_registry
        (obligation,) = tuple(registry._pending.values())
        lease = obligation.lease
        # The run is left to the recovery pass. The pass is made by hand below,
        # so that what the lost lease left behind can be read first.
        asked: list[str] = []
        monkeypatch.setattr(run.app.state.execution_service._early_recovery_passes, "request", asked.append)
        with _session_store_held(run):
            held_at = time.monotonic()
            run.release.set()
            await asyncio.wait_for(lease.wait_until_lost(), 60)
            lost_at = time.monotonic()
            await run.until(run.thread_has_left_the_run)
        # A lost lease is that run's alone: its close records nothing, and the server goes on.
        await run.until(lambda: not registry._pending)
        closed = {
            "recorded": list(registry._failures),
            "server stops": run.app.state.instance_draining.is_set(),
            "lease": str(lease.disposition),
        }
        left_behind = {
            "sessions": {"status": run.stored_status(), "terminal events": run.stored_terminal_events()},
            "audit": {
                "status": run.audit_status(),
                "terminal writes": run.terminal_writes(),
                "failure handling started": False in run.output_finalisations,
            },
        }
        # The same server's next recovery pass takes the run up, and it ends with every row once.
        _let_the_seat_lapse(run)
        await _coordinator(run).recover()
        await run.until(lambda: run.stored_terminal_events() != [])
        ended = (run.audit_status(), run.stored_status(), run.stored_terminal_events(), sorted(_output_ids(run)))
    assert closed == {"recorded": [], "server stops": False, "lease": "lost"}
    assert ended == ("completed", "completed", ["completed"], ["1", "2", "3"])
    assert lease._lease_extended_at is not None
    after_the_last_renewal = lost_at - lease._lease_extended_at
    print(f"MEASURED lease lost {after_the_last_renewal:.1f} s after its last renewal, {lost_at - held_at:.1f} s into the outage")
    # The last renewal starts before the end. It can first wait 5 s for the
    # pipeline's own statement, which holds the session's lock in this process,
    # and then 5 s for the held file; 2 s are for a loaded host.
    assert 29.0 <= after_the_last_renewal <= 41.0
    expected: dict[str, dict[str, object]] = {
        "sessions": {"status": "running", "terminal events": []},
        "audit": {"status": "running", "terminal writes": [], "failure handling started": False},
    }
    assert left_behind[record] == expected[record]


@pytest.mark.integration
@_bounded
async def test_a_run_whose_lease_could_not_be_released_is_let_go_by_itself_and_the_server_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store takes no write until after the lease's close, and answers a read all the time.

    The release gets no answer, the one look at the store gets one: that lease
    alone is let go. Nothing is recorded, the service keeps no entry for the
    run, and no early recovery pass is asked for a lease the store still holds.
    """
    closed: dict[str, object] = {}
    async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event") as run:
        service = run.app.state.execution_service
        registry = service.execution_lease_release_registry
        (obligation,) = tuple(registry._pending.values())
        lease = obligation.lease
        asked: list[str] = []
        monkeypatch.setattr(service._early_recovery_passes, "request", asked.append)
        with _session_store_held(run):
            run.release.set()
            await asyncio.wait_for(lease.wait_until_lost(), 60)
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: not registry._pending)
            closed = {
                "recorded": list(registry._failures),
                "server stops": run.app.state.instance_draining.is_set(),
                "let go": obligation.given_up,
                "the service's entries": len(service._pipeline_watchers),
                "early passes asked for": list(asked),
                "row released": _fence(run).released_at is not None,
            }
    assert closed == {
        "recorded": [],
        "server stops": False,
        "let go": True,
        "the service's entries": 0,
        "early passes asked for": [],
        "row released": False,
    }


@pytest.mark.integration
@_bounded
async def test_a_users_cancel_that_arrives_while_a_plugin_thread_waits_for_the_store_ends_the_run_as_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _ModelCallAdmissions(monkeypatch)
    with structlog.testing.capture_logs() as logs:
        async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event", through_a_transform=True) as run:
            calls.hold_the_next_row()
            # The cancel is stored only once the store answers again, as the
            # row's admission is: the row stays in its step until it is.
            calls.may_finish.clear()
            run.release.set()
            await run.until(calls.entered.is_set)
            with _session_store_held(run):
                calls.go_on.set()
                await run.until(lambda: _waits_for_the_store(logs))
                cancelling = asyncio.create_task(run.client.post(f"/api/runs/{run.run_id}/cancel", headers=run.headers))
                await asyncio.sleep(0.5)
                assert not run.thread_has_left_the_run()
            cancelled = await cancelling
            assert cancelled.status_code == 200, cancelled.text
            calls.may_finish.set()
            await run.until(run.thread_has_left_the_run)
            await run.until(lambda: run.stored_terminal_events() != [])
            assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("interrupted", "cancelled", ["cancelled"])


@pytest.mark.integration
@_bounded
async def test_a_connection_cut_at_the_commit_of_an_admitted_model_call_leaves_the_run_and_admits_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one statement that is not tried again: the attempt may be stored, so the worker leaves the run to recovery."""
    calls = _ModelCallAdmissions(monkeypatch)
    armed = threading.Event()
    # The driver connection of each attempt written once ``armed``; the first loses its commit's reply.
    written_on: list[Any] = []
    cut: list[Any] = []
    real_begin = session_service_module.begin_provider_attempt_on_connection

    def begin(connection: Any, **kwargs: Any) -> Any:
        attempt = real_begin(connection, **kwargs)
        if armed.is_set():
            written_on.append(connection.connection.dbapi_connection)
        return attempt

    monkeypatch.setattr(session_service_module, "begin_provider_attempt_on_connection", begin)
    async with _run_with_a_held_write(tmp_path, monkeypatch, hold="progress event", through_a_transform=True) as run:
        dialect = run.session_engine.dialect
        real_commit = dialect.do_commit

        def commit_whose_reply_is_lost(connection: Any) -> None:
            real_commit(connection)
            if not cut and written_on and connection.dbapi_connection is written_on[0]:
                cut.append(written_on[0])
                raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(dialect, "do_commit", commit_whose_reply_is_lost)
        # Recovery is only asked for, so the records stay as the worker left them.
        left: list[str] = []
        monkeypatch.setattr(run.app.state.execution_service._early_recovery_passes, "request", left.append)
        asked_before = calls.asked
        armed.set()
        run.release.set()
        await run.until(run.thread_has_left_the_run)
        await run.until(lambda: left != [])

        assert (len(cut), len(written_on), calls.asked - asked_before) == (1, 1, 1)
        with run.session_engine.connect() as connection:
            attempts = connection.execute(select(quota_provider_attempts_table)).all()
        assert [attempt.settled_at for attempt in attempts] == [None] * calls.asked
        assert left == [run.run_id]
        assert (run.audit_status(), run.stored_status(), run.stored_terminal_events()) == ("running", "running", [])
