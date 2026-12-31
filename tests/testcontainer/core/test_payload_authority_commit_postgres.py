"""Physical PostgreSQL replication, commit interruption and independent confirmation.

The server settings and process lifecycle belong exclusively to the private
test container. Never use an acceptance driver's provisioned PostgreSQL URL.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import Connection, event, make_url
from sqlalchemy.engine import ExceptionContext
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.payload_arbitration import limits
from tests.helpers.payload_writes import owner_uses
from tests.helpers.postgres_target import postgres_test_target, provisioned_postgres_url

from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import store as registration

pytestmark = pytest.mark.testcontainer

_PRIMARY = "/var/lib/postgresql/data"
_STANDBY = "/var/lib/postgresql/standby"
_BYTES = b"commit-bound canonical fixture"
_KEY = sha256(_BYTES).hexdigest()
_STATEMENT_MS = 300


def _await(predicate: Callable[[], bool], message: str) -> None:
    end = monotonic() + 8
    while not predicate():
        if monotonic() >= end:
            pytest.fail(message)
        sleep(0.01)


@dataclass(frozen=True, slots=True)
class _Pair:
    name: str
    url: str = field(repr=False)

    def execute(self, *args: str) -> str:
        result = subprocess.run(
            ["docker", "exec", "--user", "postgres", self.name, *args],
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    def standby_query(self, statement: str) -> str:
        return self.execute("psql", "-p", "5433", "-U", "test", "-d", "test", "-At", "-v", "ON_ERROR_STOP=1", "-c", statement)

    def replicate(self) -> None:
        self.execute("pg_basebackup", "-U", "test", "-D", _STANDBY, "-c", "fast", "-R", "-w")
        self.execute(
            "pg_ctl",
            "-D",
            _STANDBY,
            "-l",
            _STANDBY + "/server.log",
            "-o",
            "-p 5433 -h '' -c wal_receiver_status_interval=1s",
            "-w",
            "start",
        )
        assert self.standby_query("SELECT pg_is_in_recovery()") == "t"

    def pause(self) -> None:
        self.execute("pg_ctl", "-D", _STANDBY, "-m", "fast", "-w", "stop")

    @contextmanager
    def admin(self) -> Iterator[psycopg.Connection]:
        uri = make_url(self.url).set(drivername="postgresql").render_as_string(hide_password=False)
        with psycopg.connect(uri, autocommit=True, connect_timeout=5) as conn:
            assert conn.execute("SHOW cluster_name").fetchone() == (self.name,)
            yield conn

    def standby_required(self, required: bool) -> None:
        with self.admin() as admin:
            if required:
                admin.execute("ALTER SYSTEM SET synchronous_standby_names = '*'")
            else:
                admin.execute("ALTER SYSTEM RESET synchronous_standby_names")
            assert admin.execute("SELECT pg_reload_conf()").fetchone() == (True,)
            _await(
                lambda: admin.execute("SHOW synchronous_standby_names").fetchone() == (("*" if required else ""),),
                "Disposable server did not reload its replication policy",
            )


@contextmanager
def disposable_pair() -> Iterator[_Pair]:
    if provisioned_postgres_url() is not None:
        pytest.fail("Physical standby exercise requires its own disposable test container")
    name = f"elspeth-commit-{uuid4().hex}"
    # Keep PID 1 alive after the old primary exits. Only one port is ever
    # mapped. The standby streams over the container's private Unix socket.
    with postgres_test_target(
        driver="psycopg",
        username="test",
        dbname="test",
        name=name,
        command=["sh", "-ec", f'docker-entrypoint.sh postgres -c cluster_name={name} & wait "$!"; exec sleep 120'],
        mem_limit="512m",
        memswap_limit="512m",
    ) as url:
        yield _Pair(name, url)


@pytest.fixture
def pair() -> Iterator[_Pair]:
    with disposable_pair() as servers:
        yield servers


def _interrupt(pair: _Pair, pid: int, *, disconnect: bool) -> None:
    try:
        with pair.admin() as admin:

            def waiting() -> bool:
                return admin.execute("SELECT state, wait_event, query FROM pg_stat_activity WHERE pid = %s", (pid,)).fetchone() == (
                    "active",
                    "SyncRep",
                    "COMMIT",
                )

            _await(waiting, "COMMIT never reached synchronous replication")
            sleep((_STATEMENT_MS + 100) / 1000)
            assert waiting(), "COMMIT did not outlive the ordinary statement budget"
            if disconnect:
                assert admin.execute("SELECT pg_terminate_backend(%s)", (pid,)).fetchone() == (True,)
            else:
                assert admin.execute("SELECT pg_cancel_backend(%s)", (pid,)).fetchone() == (True,)
    except BaseException:
        # Also release a real wait if the observation itself failed.
        pair.standby_required(False)
        raise


@contextmanager
def _interrupt_commit(db: LandscapeDB, pair: _Pair, *, disconnect: bool) -> Iterator[None]:
    """Name a standby after the last check of the settings, before COMMIT."""
    notices: list[str | None] = []
    lost: list[bool] = []
    interrupter: Future[None] | None = None

    def observe_error(context: ExceptionContext) -> None:
        lost.append(context.is_disconnect)

    def at_exemption(conn: Connection, cursor: object, statement: str, params: object, context: object, many: bool) -> None:
        nonlocal interrupter
        if statement != "SET LOCAL statement_timeout = '0ms'":
            return
        assert interrupter is None
        driver = conn.connection.driver_connection
        assert isinstance(driver, psycopg.Connection)
        assert driver.execute("SHOW statement_timeout").fetchone() == (f"{_STATEMENT_MS}ms",)
        driver.add_notice_handler(lambda notice: notices.append(notice.severity_nonlocalized))
        pair.standby_required(True)
        _await(lambda: driver.execute("SHOW synchronous_standby_names").fetchone() == ("*",), "Deciding connection missed reload")
        interrupter = pool.submit(_interrupt, pair, driver.info.backend_pid, disconnect=disconnect)

    with ThreadPoolExecutor(max_workers=1) as pool:
        event.listen(db.engine, "handle_error", observe_error)
        event.listen(db.engine, "before_cursor_execute", at_exemption)
        try:
            yield
        finally:
            event.remove(db.engine, "before_cursor_execute", at_exemption)
            event.remove(db.engine, "handle_error", observe_error)
            try:
                if interrupter is not None:
                    interrupter.result()
            finally:
                pair.standby_required(False)
        assert interrupter is not None
        if disconnect:
            assert lost == [True]
        else:
            assert not lost and "WARNING" in notices


@pytest.mark.parametrize("disconnect", [True, False])
def test_interrupted_commit_reads_exact_owner_once(pair: _Pair, tmp_path: Path, disconnect: bool) -> None:
    policy = RunPayloadPolicy(limits=replace(limits(), statement_timeout_ms=_STATEMENT_MS, idle_timeout_ms=10000))
    with LandscapeDB.from_url(pair.url) as db:
        store = active_run_payload(db, tmp_path / "payload", "writer", policy=policy)
        pair.replicate()
        pair.pause()
        expected = {(store.binding.namespace, "RUN", "writer", "CONTENT", "", _KEY)}
        with (
            patch.object(registration, "write_uses_on", wraps=registration.write_uses_on) as write,
            patch.object(registration, "recorded_on", wraps=registration.recorded_on) as read,
            _interrupt_commit(db, pair, disconnect=disconnect),
        ):
            assert store.store(_BYTES) == _KEY
        write.assert_called_once()
        read.assert_called_once()
        writer = write.call_args.args[0]
        reader, facts = read.call_args.args
        assert writer.closed and reader.closed and writer is not reader
        assert set(facts) == owner_uses(db, "RUN", "writer") == expected
        assert store.retrieve(_KEY) == _BYTES
