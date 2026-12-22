"""A short PostgreSQL stall must not end a payload acquisition."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import Connection, Engine, create_engine, event, make_url, text
from sqlalchemy.exc import DBAPIError
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_arbitration import limits
from tests.unit.core.payload_ledger.test_phase_retry import (
    Counts,
    PhaseRetryCases,
    attempt_states,
    first_call_fails,
    hold_database,
    record_counts,
    shipped_store,
)
from tests.unit.core.payload_ledger.test_store import _DATA, _KEY, _store

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import PayloadAttemptState
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger import store as module

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"retry_{uuid4().hex}"
    creator = create_engine(postgres_url)
    try:
        with creator.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        creator.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:
        yield db


@pytest.fixture
def counts(monkeypatch: pytest.MonkeyPatch) -> Counts:
    return record_counts(monkeypatch)


@pytest.fixture
def admin(postgres_url: str) -> Iterator[Engine]:
    engine = create_engine(postgres_url, isolation_level="AUTOCOMMIT")
    try:
        yield engine
    finally:
        engine.dispose()


def _pid(conn: Connection) -> int:
    return int(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())


def _terminate(admin: Engine, pid: int) -> None:
    with admin.connect() as conn:
        assert conn.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}).scalar_one() is True


class TestPostgresPhaseRetry(PhaseRetryCases):
    @pytest.mark.parametrize("phase", ["claim", "seal"])
    def test_backend_terminated_before_commit_repeats_the_phase_on_a_new_session(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, admin: Engine, phase: str
    ) -> None:
        store = _store(ledger_db, tmp_path)
        pids: list[int] = []

        def lose_session(conn: Connection) -> None:
            _terminate(admin, pids[0])
            conn.exec_driver_sql("SELECT 1")

        def observed(original: Callable[..., Any]) -> Callable[..., Any]:
            run, _ = first_call_fails(original, lose_session)

            def record(conn: Connection, *args: Any, **kwargs: Any) -> Any:
                pids.append(_pid(conn))
                return run(conn, *args, **kwargs)

            return record

        target = "claim_on" if phase == "claim" else "seal_on"
        original = module.claim_on if phase == "claim" else module.seal_on
        with patch.object(module, target, side_effect=observed(original)):
            sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        assert len(pids) == 2 and pids[0] != pids[1]
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]
        assert store.read_held(sealed, _KEY) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": phase, "reason": "disconnect"}]
        assert counts.exhausted.added == []

    def test_backend_terminated_during_a_confirmation_read_repeats_the_read(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, admin: Engine
    ) -> None:
        store = _store(ledger_db, tmp_path)
        matches = module.matches_attempt_on
        pids: list[int] = []

        def lose_first_read(conn: Connection, *args: Any, **kwargs: Any) -> Any:
            pids.append(_pid(conn))
            if len(pids) == 1:
                _terminate(admin, pids[0])
            return matches(conn, *args, **kwargs)

        with (
            patch.object(module, "matches_attempt_on", side_effect=lose_first_read),
            patch.object(module, "claim_on", wraps=module.claim_on) as claim,
        ):
            sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        assert claim.call_count == 1
        assert len(pids) == 3 and pids[0] != pids[1]
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]
        assert store.read_held(sealed, _KEY) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": "confirmation", "reason": "disconnect"}]

    def test_idle_session_ended_by_the_server_repeats_the_phase(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = replace(_store(ledger_db, tmp_path), limits=replace(limits(), idle_timeout_ms=200))

        def stall(conn: Connection) -> None:
            sleep(0.8)
            conn.exec_driver_sql("SELECT 1")

        claim, claims = first_call_fails(module.claim_on, stall)
        with patch.object(module, "claim_on", side_effect=claim):
            sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        assert len(claims) == 2
        assert attempt_states(ledger_db) == [PayloadAttemptState.SEALED]
        assert store.read_held(sealed, _KEY) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": "claim", "reason": "idle_timeout"}]

    def test_statement_limit_repeats_the_phase(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = replace(_store(ledger_db, tmp_path), limits=replace(limits(), statement_timeout_ms=300))

        def slow_statement(conn: Connection) -> None:
            conn.exec_driver_sql("SELECT pg_sleep(3)")

        claim, claims = first_call_fails(module.claim_on, slow_statement)
        with patch.object(module, "claim_on", side_effect=claim):
            sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        assert len(claims) == 2
        assert store.read_held(sealed, _KEY) == _DATA
        assert counts.waits.added == counts.retries.added == [{"phase": "claim", "reason": "statement_timeout"}]

    def test_statement_cancelled_by_a_user_is_not_repeated(
        self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts, admin: Engine
    ) -> None:
        store = _store(ledger_db, tmp_path)

        def cancelled(conn: Connection) -> None:
            pid = _pid(conn)

            def cancel() -> None:
                waiting = text("SELECT state = 'active' AND query LIKE '%pg_sleep%' FROM pg_stat_activity WHERE pid = :pid")
                with admin.connect() as other:
                    while not other.execute(waiting, {"pid": pid}).scalar_one():
                        sleep(0.01)
                    assert other.execute(text("SELECT pg_cancel_backend(:pid)"), {"pid": pid}).scalar_one() is True

            with ThreadPoolExecutor(max_workers=1) as pool:
                canceller = pool.submit(cancel)
                try:
                    conn.exec_driver_sql("SELECT pg_sleep(1.5)")
                finally:
                    canceller.result()

        claim, claims = first_call_fails(module.claim_on, cancelled)
        with patch.object(module, "claim_on", side_effect=claim), pytest.raises(DBAPIError) as failure:
            store.acquire(_DATA, deadline=monotonic() + 20)
        assert failure.value.orig.diag.sqlstate == "57014"
        assert arbitration._transient(failure.value, ledger_db) is None
        assert len(claims) == 1
        assert attempt_states(ledger_db) == []
        assert counts.nothing()

    def test_each_repeat_after_a_lock_wait_uses_a_new_session(self, ledger_db: LandscapeDB, tmp_path: Path, counts: Counts) -> None:
        store = _store(ledger_db, tmp_path)
        discarded: list[object] = []

        def invalidated(dbapi_connection: object, record: object, exception: object) -> None:
            discarded.append(exception)

        release = Event()
        event.listen(ledger_db.engine, "invalidate", invalidated)
        try:
            with hold_database(ledger_db, release), ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(lambda: (sleep(0.6), release.set()))
                sealed = store.acquire(_DATA, deadline=monotonic() + 20)
        finally:
            event.remove(ledger_db.engine, "invalidate", invalidated)
        assert store.read_held(sealed, _KEY) == _DATA
        waits = Counts.of(counts.waits, phase="claim", reason="lock")
        assert waits >= 1 and len(discarded) == waits


class TestPostgresShippedLimits:
    def test_a_three_second_namespace_hold_does_not_end_a_claim(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, policy = shipped_store(ledger_db, tmp_path)
        release = Event()
        with hold_database(ledger_db, release), ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(lambda: (sleep(3), release.set()))
            sealed = store.acquire(_DATA, deadline=policy.deadline())
        assert store.read_held(sealed, _KEY) == _DATA

    def test_a_client_stalled_inside_a_claim_does_not_end_it(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        store, policy = shipped_store(ledger_db, tmp_path)

        def stall(conn: Connection) -> None:
            sleep(3.5)
            conn.exec_driver_sql("SELECT 1")

        claim, claims = first_call_fails(module.claim_on, stall)
        with patch.object(module, "claim_on", side_effect=claim):
            sealed = store.acquire(_DATA, deadline=policy.deadline())
        assert len(claims) == 1
        assert store.read_held(sealed, _KEY) == _DATA
