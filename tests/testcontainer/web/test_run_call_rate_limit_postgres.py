"""Execution permissions from independent processes on one PostgreSQL."""

from __future__ import annotations

import multiprocessing
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from multiprocessing.connection import Connection
from uuid import uuid4

import pytest
from sqlalchemy import Engine, event, func, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from tests.helpers.postgres_target import postgres_test_target

from elspeth.web.coordination import rate_limit_authority
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.coordination.rate_limit_authority import RepositoryRateLimitAuthority
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import rate_limit_buckets_table as buckets
from elspeth.web.sessions.models import rate_limit_events_table as events

pytestmark = pytest.mark.testcontainer
_KEY = b"s" * 32
_ADMISSION = rate_limit_authority._ADMIT_RUN_CALL


@pytest.fixture(scope="module")
def database() -> Iterator[Engine]:
    with postgres_test_target(driver="psycopg") as url:
        engine = create_session_engine(url)
        try:
            buckets.create(engine)
            events.create(engine)
            yield engine
        finally:
            engine.dispose()


def _at(patch: pytest.MonkeyPatch, instant: datetime) -> None:
    # PostgreSQL evaluates the same admission statement at a controlled instant.
    admission = _ADMISSION.compile(dialect=postgresql.dialect(paramstyle="named"))
    assert admission.string.count("clock_timestamp()") == 1
    fixed = {name: value for name, value in admission.params.items() if value is not None}
    statement = text(admission.string.replace("clock_timestamp()", ":instant")).bindparams(instant=instant, **fixed)
    patch.setattr(rate_limit_authority, "_ADMIT_RUN_CALL", statement)


def _receive(pipe: Connection):
    assert pipe.poll(180)
    return pipe.recv()


def _contend(url: str, service: str, limit: int, index: int, count_first: bool, instant: datetime, pipe: Connection) -> None:
    from tests.helpers.child_executor_lifecycle import child_executor_lifecycle

    with child_executor_lifecycle(), pipe, pytest.MonkeyPatch.context() as patch:
        wall = time.time
        patch.setattr(time, "time", lambda: wall() + (86400 if index % 2 else -86400))
        _at(patch, instant)
        engine = create_session_engine(url, pool_pre_ping=True, connect_args={"application_name": service})
        try:
            authority = RepositoryRateLimitAuthority(engine, signing_key=_KEY)
            ask = authority.admit_run_call
            barrier = True

            @event.listens_for(authority._run_engine, "before_execute", retval=True)
            def synchronize(conn, clause, multiparams, params, options):
                nonlocal barrier
                if clause is rate_limit_authority._LOCK_RUN_BUCKET:
                    # Serialization is independent of the production timeout proof.
                    conn.exec_driver_sql("SET LOCAL statement_timeout = '300s'")
                    conn.exec_driver_sql("SET LOCAL lock_timeout = '300s'")
                    if not barrier:
                        return clause, multiparams, params
                    barrier = False
                    pipe.send(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
                    assert _receive(pipe) == "ask"
                    if count_first:
                        # The final UPDATE still waits, after taking its snapshot.
                        clause = text(
                            "SELECT window_seconds, request_limit, expires_at, false AS created "
                            "FROM rate_limit_buckets WHERE subject_digest = :digest"
                        )
                return clause, multiparams, params

            pipe.send(ask(service, limit))
            if not count_first:
                assert _receive(pipe) == "create"
                barrier = True
                allowed = 0
                for _ in range(limit + 1):
                    if not ask(service + ".fresh", limit).allowed:
                        break
                    allowed += 1
                pipe.send(allowed)
                if index == 0:
                    commit = engine.dialect.do_commit

                    def lose_reply(connection) -> None:
                        commit(connection)
                        raise OperationalError("commit", {}, ConnectionError())

                    with pytest.MonkeyPatch.context() as lost:
                        lost.setattr(engine.dialect, "do_commit", lose_reply)
                        with pytest.raises(OperationalError):
                            ask(service + ".lost", 2)
                    pipe.send(ask(service + ".lost", 2))
        finally:
            engine.dispose()


def _observe_contenders(database: Engine, service: str, parents: list[Connection]) -> None:
    pids = {_receive(parent) for parent in parents}
    assert len(pids) == len(parents)
    for parent in parents:
        parent.send("ask")
    deadline = time.monotonic() + 180
    while True:
        with database.connect() as observer:
            waiting = observer.scalars(
                text("SELECT pid FROM pg_stat_activity WHERE application_name = :name AND wait_event_type = 'Lock'"),
                {"name": service},
            ).all()
        if set(waiting) == pids:
            return
        assert time.monotonic() < deadline, waiting


def _peak(grants):
    return max(sum(end - timedelta(minutes=1) < start <= end for start in grants) for end in grants)


@pytest.mark.parametrize(("workers", "limit"), [(2, 30), (6, 50)])
@pytest.mark.parametrize("count_first", [False, True], ids=["production", "count-first-control"])
def test_rolling_grants_under_contention(
    database: Engine, workers: int, limit: int, count_first: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = str(uuid4())
    authority = RepositoryRateLimitAuthority(database, signing_key=_KEY)
    digest = authority._digest("run_calls", service)
    with database.connect() as conn:
        instant = database_now(conn)
    _at(monkeypatch, instant)
    ctx = multiprocessing.get_context("spawn")
    url = database.url.render_as_string(hide_password=False)
    pipes = [ctx.Pipe() for _ in range(workers)]
    parents = [parent for parent, _ in pipes]
    processes = [
        ctx.Process(target=_contend, args=(url, service, limit, index, count_first, instant, child))
        for index, (_, child) in enumerate(pipes)
    ]
    try:
        for _ in range(limit - 1):
            assert authority.admit_run_call(service, limit).allowed
        with database.begin() as lock:
            lock.execute(select(buckets).where(buckets.c.subject_digest == digest).with_for_update()).one()
            for process in processes:
                process.start()
            _observe_contenders(database, service, parents)
        answers = [_receive(parent) for parent in parents]
        expected = workers if count_first else 1
        assert sum(answer.allowed for answer in answers) == expected
        with database.connect() as conn:
            times = conn.scalars(select(events.c.occurred_at).where(events.c.subject_digest == digest)).all()
            assert len(times) == _peak(times) == limit - 1 + expected
            assert set(times) == {instant}
            assert conn.scalar(select(buckets.c.expires_at).where(buckets.c.subject_digest == digest)) == instant + timedelta(minutes=1)
        if count_first:
            assert len(times) > limit
        else:

            def hold_first_insert(conn):
                fresh = authority._digest("run_calls", service + ".fresh")
                query = select(buckets.c.subject_digest).where(buckets.c.subject_digest == fresh)
                assert conn.scalar(query) == fresh
                with database.connect() as observer:
                    assert observer.scalar(query) is None
                for parent in parents:
                    parent.send("create")
                _observe_contenders(database, service, parents)

            event.listen(authority._run_engine, "commit", hold_first_insert)
            try:
                assert authority.admit_run_call(service + ".fresh", limit).allowed
            finally:
                event.remove(authority._run_engine, "commit", hold_first_insert)
            assert sum(_receive(parent) for parent in parents) == limit - 1
            assert _receive(parents[0]).allowed
        for process in processes:
            process.join(180)
            assert process.exitcode == 0
        if not count_first:
            peer = RepositoryRateLimitAuthority(database, signing_key=_KEY)
            for suffix, rate in [("", limit), (".fresh", limit), (".lost", 2)]:
                name = service + suffix
                assert not peer.admit_run_call(name, rate).allowed
                key = peer._digest("run_calls", name)
                with database.connect() as conn:
                    grants = conn.scalars(select(events.c.occurred_at).where(events.c.subject_digest == key)).all()
                assert len(grants) == _peak(grants) == rate
    finally:
        for process in processes:
            if process.is_alive():
                process.kill()
                process.join()
        for parent, child in pipes:
            parent.close()
            child.close()


def test_expiry_rate_change_and_cleanup_skip_locked_bucket(database: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    authority = RepositoryRateLimitAuthority(database, signing_key=_KEY)
    ask = authority.admit_run_call
    service, other = str(uuid4()), str(uuid4())
    with database.connect() as conn:
        # Keep unrelated services in this module out of the cleanup batch.
        now = database_now(conn) - timedelta(days=1)
    _at(monkeypatch, now)
    assert ask(service, 1).allowed
    assert ask(other, 1).allowed
    _at(monkeypatch, now + timedelta(milliseconds=250))
    assert ask(service, 2).allowed
    assert ask(service, 1).retry_after == 59.75
    _at(monkeypatch, now + timedelta(seconds=60))
    assert ask(service, 1).retry_after == 0.25
    digest = authority._digest("run_calls", service)
    other_digest = authority._digest("run_calls", other)
    _at(monkeypatch, now + timedelta(seconds=60.25))
    with database.begin() as lock:
        lock.execute(select(buckets).where(buckets.c.subject_digest == digest).with_for_update()).one()
        assert ask(str(uuid4()), 1).allowed
        assert lock.scalar(select(func.count()).select_from(events).where(events.c.subject_digest == other_digest)) == 0
        assert lock.scalar(select(func.count()).select_from(events).where(events.c.subject_digest == digest)) == 1
    assert ask(service, 1).allowed
    with database.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(events).where(events.c.subject_digest == digest)) == 1
    _at(monkeypatch, now + timedelta(seconds=59))
    assert ask(service, 2).allowed
    with database.connect() as conn:
        assert conn.scalar(select(buckets.c.expires_at).where(buckets.c.subject_digest == digest)) == now + timedelta(seconds=120.25)


@pytest.mark.parametrize("damaged", ["policy", "event", "start", "summary", "late"])
def test_postgres_damage_is_not_replaced(database: Engine, damaged: str, monkeypatch: pytest.MonkeyPatch) -> None:
    authority = RepositoryRateLimitAuthority(database, signing_key=_KEY)
    service = str(uuid4())
    digest = authority._digest("run_calls", service)
    with database.connect() as conn:
        now = database_now(conn)
    _at(monkeypatch, now)
    assert authority.admit_run_call(service, 1).allowed
    with database.begin() as conn:
        if damaged == "policy":
            conn.execute(update(buckets).where(buckets.c.subject_digest == digest).values(window_seconds=61))
        elif damaged == "event":
            conn.execute(update(events).where(events.c.subject_digest == digest).values(expires_at=events.c.occurred_at))
        elif damaged == "start":
            conn.execute(update(events).where(events.c.subject_digest == digest).values(occurred_at=now - timedelta(seconds=1)))
        else:
            expiry = now + timedelta(seconds=10 if damaged == "summary" else 61)
            conn.execute(update(buckets).where(buckets.c.subject_digest == digest).values(expires_at=expiry))
    _at(monkeypatch, now + timedelta(seconds=11))
    assert authority.admit_run_call(str(uuid4()), 1).allowed
    with pytest.raises(RuntimeError):
        authority.admit_run_call(service, 2)
    with database.connect() as conn:
        assert conn.scalar(select(buckets.c.request_limit).where(buckets.c.subject_digest == digest)) == 1
        assert conn.scalar(select(func.count()).select_from(events).where(events.c.subject_digest == digest)) == 1


@pytest.mark.parametrize("rollback", [False, True])
def test_transaction_settings_and_post_lock_clock(database: Engine, rollback: bool) -> None:
    url = database.url.render_as_string(hide_password=False)
    engine = create_session_engine(url, pool_size=1, max_overflow=0, isolation_level="SERIALIZABLE")
    probe = "SELECT pg_backend_pid(), current_setting('transaction_isolation'), current_setting('lock_timeout'), current_setting('statement_timeout')"
    observed = []
    statements = 0
    try:
        with engine.connect() as conn:
            before = conn.exec_driver_sql(probe).one()
        assert before[1] == "serializable"

        @event.listens_for(engine, "before_cursor_execute")
        def count_statements(conn, cursor, statement, parameters, context, executemany):
            nonlocal statements
            statements += 1

        @event.listens_for(engine, "before_execute")
        def observe(conn, clause, multiparams, params, options):
            if clause is rate_limit_authority._LOCK_RUN_BUCKET:
                assert statements == 1  # Only timeout setup precedes the lock.
                observed.append(conn.exec_driver_sql(probe).one())
            if clause is rate_limit_authority._ADMIT_RUN_CALL:
                observed.append(database_now(conn))
                if rollback:
                    raise ConnectionError

        authority = RepositoryRateLimitAuthority(engine, signing_key=_KEY)
        service = str(uuid4())
        if rollback:
            with pytest.raises(ConnectionError):
                authority.admit_run_call(service, 1)
        else:
            assert authority.admit_run_call(service, 1).allowed
        assert tuple(observed[0]) == (before[0], "read committed", "3s", "4s")
        with engine.connect() as conn:
            assert conn.exec_driver_sql(probe).one() == before
            digest = authority._digest("run_calls", service)
            granted = conn.scalar(select(events.c.occurred_at).where(events.c.subject_digest == digest))
            if rollback:
                assert granted is None
            else:
                assert observed[1] <= granted <= database_now(conn)
    finally:
        engine.dispose()
