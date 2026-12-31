"""Real PostgreSQL takeover fencing and indexed payload and scheduler reads."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from threading import Event
from time import sleep
from typing import Any

import pytest
from sqlalchemy import Connection, event, select
from sqlalchemy.engine import ExceptionContext
from tests.fixtures import payload_postgres
from tests.fixtures.landscape import expire_leader_seat
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.fixtures.run_payload_admission import completed_source, promoted, staged
from tests.testcontainer.core.test_coordination_deadline_finalization_postgres import _wait_for_blocker
from tests.unit.core.payload_ledger.test_cut_regressions import _enqueue, _file_events, _start, _statements

from elspeth.contracts.enums import RunMode, RunStatus
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.scheduler import TokenWorkStatus
from elspeth.core.checkpoint.recovery import NonResumableRunError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.scheduler.leases import SchedulerLeaseRepository
from elspeth.core.landscape.schema import payload_namespaces_table, runs_table
from elspeth.core.payload_ledger.files import MissingPayloadError
from elspeth.core.payload_ledger.member import for_member
from elspeth.core.payload_ledger.uses import PayloadUse, sites_on, write_uses_on

ledger_db = payload_postgres.ledger_db
pytestmark = pytest.mark.testcontainer


def test_concurrent_file_reports_keep_one_event(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(ledger_db, tmp_path)
    leader = run.authority.token
    assert leader
    member = for_member(run, member_token=leader.membership)
    key = run.store(b"registered")
    (run.binding.root / key[:2] / key).unlink()
    with ThreadPoolExecutor(max_workers=2) as pool:
        for result in (pool.submit(run.retrieve, key), pool.submit(member.retrieve, key)):
            with pytest.raises(MissingPayloadError):
                result.result(timeout=15)
    assert [row[1] for row in _file_events(ledger_db)] == ["payload_missing"]


def test_postgres_takeover_during_member_registration_has_no_lock_cycle(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(ledger_db, tmp_path)
    leader = run.authority.token
    assert leader
    member = for_member(run, member_token=leader.membership)
    expire_leader_seat(ledger_db, run.run_id)
    pids: Queue[int] = Queue()
    repo = RunCoordinationRepository(ledger_db.engine)
    worker_locked = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:

        def takeover() -> None:
            assert worker_locked.wait(timeout=8)

            def wait(conn: Connection, cursor: object, sql: str, *args: object) -> None:
                if "FROM run_workers " in sql.replace("\n", " ") and "FOR UPDATE" in sql:
                    pids.put(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())

            event.listen(ledger_db.engine, "before_cursor_execute", wait)
            try:
                repo.acquire_run_leadership(
                    run_id=run.run_id, worker_id="next", entry_point="resume", window_seconds=60, payload_binding=run.binding
                )
            finally:
                event.remove(ledger_db.engine, "before_cursor_execute", wait)

        pending = pool.submit(takeover)

        def locked(conn: Connection, cursor: object, sql: str, *args: object) -> None:
            if sql.startswith("UPDATE run_workers SET status=") and not worker_locked.is_set():
                worker = conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
                worker_locked.set()
                _wait_for_blocker(ledger_db, waiter=pids.get(timeout=5), blocker=worker)

        event.listen(ledger_db.engine, "after_cursor_execute", locked)
        try:
            member.store(b"member")
        finally:
            event.remove(ledger_db.engine, "after_cursor_execute", locked)
        pending.result(timeout=15)


def test_a_leader_and_its_own_claim_register_without_a_lock_cycle(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(ledger_db, tmp_path)
    leader = run.authority.token
    assert leader
    member = for_member(run, member_token=leader.membership)
    fenced, member_pid = Event(), Queue[int]()
    refused: list[str] = []

    def refuse(context: ExceptionContext) -> None:
        refused.append(str(context.original_exception))

    def registers() -> None:
        assert fenced.wait(timeout=8)
        member.store(b"member")

    def between(conn: Connection, cursor: object, sql: str, *args: object) -> None:
        text = " ".join(sql.split())
        if not text.startswith("SELECT runs.run_id FROM runs WHERE") or "FOR " not in text:
            return
        pid = conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
        if "FROM run_workers" not in text:
            member_pid.put(pid)
        elif not fenced.is_set():
            # The seat is renewed. The claim writer now holds the worker row and asks for the run.
            fenced.set()
            member_pid.get(timeout=5)
            sleep(0.5)

    event.listen(ledger_db.engine, "before_cursor_execute", between)
    event.listen(ledger_db.engine, "handle_error", refuse)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(registers)
            run.store(b"leader")
            pending.result(timeout=15)
    finally:
        event.remove(ledger_db.engine, "before_cursor_execute", between)
        event.remove(ledger_db.engine, "handle_error", refuse)
    # A retry would hide the cycle, so count what the database refused.
    assert fenced.is_set() and refused == []


def test_a_replay_start_waits_for_its_parent_before_the_namespace(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    completed_source(ledger_db, tmp_path, payloads=1)
    child = staged(ledger_db, tmp_path, run_id="child", source_run_id="origin")
    pids: Queue[int] = Queue()

    def starts(conn: Connection, cursor: object, sql: str, *args: object) -> None:
        text = " ".join(sql.split())
        if text.startswith("SELECT runs.run_id FROM runs WHERE") and text.endswith("FOR KEY SHARE"):
            pids.put(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())

    with ledger_db.engine.connect() as export, ledger_db.engine.connect() as other, ThreadPoolExecutor(max_workers=1) as pool:
        holder = export.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
        export.execute(select(runs_table.c.run_id).where(runs_table.c.run_id == "origin").with_for_update())
        event.listen(ledger_db.engine, "before_cursor_execute", starts)
        try:
            pending = pool.submit(promoted, child, mode=RunMode.REPLAY)
            _wait_for_blocker(ledger_db, waiter=pids.get(timeout=10), blocker=holder)
            # An export of the parent holds the run and asks for the namespace next.
            assert len(other.execute(select(payload_namespaces_table.c.namespace).with_for_update(nowait=True)).all()) == 1
            other.rollback()
        finally:
            event.remove(ledger_db.engine, "before_cursor_execute", starts)
            export.rollback()
        pending.result(timeout=15)


@pytest.mark.parametrize("purpose", ["export", "reconciliation"])
def test_terminal_takeover_bounds_wait_before_first_lock(ledger_db: LandscapeDB, tmp_path: Path, purpose: str) -> None:
    run = _start(ledger_db, tmp_path)
    repo = RunCoordinationRepository(ledger_db.engine)
    with _statements(ledger_db) as sql, pytest.raises(NonResumableRunError):
        if purpose == "export":
            repo.acquire_export_leadership(run_id=run.run_id, worker_id="next", window_seconds=60, payload_binding=run.binding)
        else:
            repo.acquire_reconciliation_leadership(
                run_id=run.run_id, worker_id="next", window_seconds=60, expected_status=RunStatus.COMPLETED, payload_binding=run.binding
            )
    assert next(i for i, q in enumerate(sql) if q.startswith("SET LOCAL lock_timeout")) < next(
        i for i, q in enumerate(sql) if "FOR UPDATE" in q
    )


def test_postgres_payload_prefix_and_claim_indexes(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    run = _start(ledger_db, tmp_path)
    _enqueue(run, 0)
    facts = [
        PayloadUse(run.binding.namespace, "RUN", run.run_id, "CONTENT", stable_hash(i) + "a" * 64, stable_hash(i)) for i in range(2500)
    ]
    with ledger_db.write_connection() as conn:
        write_uses_on(conn, facts)
        conn.exec_driver_sql("ANALYZE payload_uses")
    plans: list[str] = []

    def explain(conn: Connection, cursor: object, sql: str, params: Any, *args: object) -> None:
        if sql.startswith("SELECT") and ("FROM payload_uses" in sql or "FROM token_work_items" in sql):
            plans.append("\n".join(row[0] for row in conn.exec_driver_sql("EXPLAIN " + sql, params)))

    with ledger_db.read_only_connection() as conn:
        event.listen(conn, "before_cursor_execute", explain)
        assert sites_on(conn, namespace=run.binding.namespace, run_id=run.run_id, prefixes=[stable_hash(7)]) == {facts[7]}
        assert SchedulerLeaseRepository._candidate_on(conn, run_id=run.run_id, status=TokenWorkStatus.READY)
    prefix, claim = plans
    assert any("Index Cond" in line and "site" in line and ">=" in line and "<=" in line for line in prefix.splitlines()), prefix
    assert "ix_token_work_items_ready" in claim and "Sort" not in claim, claim
