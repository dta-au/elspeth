"""Physical PostgreSQL replication, commit interruption and disposable failover.

The server settings and process lifecycle belong exclusively to the private
test container. Never use an acceptance driver's provisioned PostgreSQL URL.
"""

from __future__ import annotations

import os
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
from sqlalchemy import Connection, event, make_url, select
from sqlalchemy.engine import ExceptionContext
from tests.helpers.postgres_target import postgres_test_target, provisioned_postgres_url
from tests.unit.core.payload_ledger.test_arbitration import limits
from tests.unit.core.payload_ledger.test_effects import _local
from tests.unit.core.payload_ledger.test_issuance import _plan, reserve_for_test

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_permits_table as permits
from elspeth.core.landscape.schema import payload_reservations_table as reservations
from elspeth.core.landscape.schema import payload_work_table as work
from elspeth.core.payload_ledger import effects, issuance
from elspeth.core.payload_ledger.arbitration import ArbitrationScope, arbitrate
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, PayloadDurabilityError, durable_transaction
from elspeth.core.payload_ledger.liveness import LockMode
from elspeth.core.payload_ledger.provisioning import provision_payload_root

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

    def require_standby_permit(self, permit: issuance.Issuance) -> None:
        # Sample after the local commit. Require the sender to have seen both
        # flush and replay through that position on our single standby.
        with self.admin() as admin:
            position = admin.execute("SELECT pg_current_wal_flush_lsn()").fetchone()
            assert position is not None
            _await(
                lambda: (
                    admin.execute(
                        "SELECT flush_lsn >= %s::pg_lsn, replay_lsn >= %s::pg_lsn FROM pg_stat_replication",
                        (position[0], position[0]),
                    ).fetchall()
                    == [(True, True)]
                ),
                "Standby did not acknowledge durable replay of the local permit",
            )
        epoch, member = permit.reservation.epoch, permit.reservation.member
        assert self.standby_query(
            "SELECT namespace, sha256, incarnation, epoch_id, work_id, executor_id, issuance_id, state FROM payload_permits"
        ) == (
            f"{epoch.binding.namespace}|{member.sha256}|{member.incarnation}|{epoch.epoch_id}|{member.work_id}|"
            f"{epoch.executor_id}|{permit.issuance_id}|ISSUING"
        )

    def pause(self) -> None:
        self.execute("pg_ctl", "-D", _STANDBY, "-m", "fast", "-w", "stop")

    def promote(self) -> None:
        # Keep the former primary down before restarting the isolated copy.
        # Disable the receiver to prevent fetching any of the missing WAL.
        self.execute("pg_ctl", "-D", _PRIMARY, "-m", "fast", "-w", "stop")
        self.execute(
            "pg_ctl",
            "-D",
            _STANDBY,
            "-l",
            _STANDBY + "/server.log",
            "-o",
            "-p 5432 -c primary_conninfo='' -c cluster_name=promoted",
            "-w",
            "start",
        )
        self.execute("pg_ctl", "-D", _STANDBY, "-w", "promote")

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
        pytest.skip("Physical standby exercise requires its own disposable test container")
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


@contextmanager
def _scope(db: LandscapeDB, binding: PayloadBinding) -> Iterator[ArbitrationScope]:
    budget = replace(limits(), statement_timeout_ms=_STATEMENT_MS, idle_timeout_ms=10000)
    with arbitrate(db, binding, LockMode.EXCLUSIVE, limits=budget, deadline=monotonic() + 60, owner_id="probe") as scope:
        yield scope


def _canonical(binding: PayloadBinding) -> Path:
    path = binding.root / _KEY[:2] / _KEY
    path.parent.mkdir(mode=0o700)
    path.write_bytes(_BYTES)
    return path


def test_standby_profile_refuses_only_the_permit_and_a_locally_confirmed_permit_is_replicated_once(pair: _Pair, tmp_path: Path) -> None:
    with LandscapeDB.from_url(pair.url) as db:
        binding = provision_payload_root(db, tmp_path / "payload")
        path = _canonical(binding)
        with _scope(db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
            reservation = reserve_for_test(db, binding, owner.epoch, sha256=_KEY)
            pair.replicate()
            pair.standby_required(True)
            try:
                with pair.admin() as admin:
                    _await(
                        lambda: admin.execute("SELECT state, sync_state FROM pg_stat_replication").fetchall() == [("streaming", "sync")],
                        "Expected one synchronous streaming standby",
                    )
                # An ordinary ledger write is durable on the primary. The removal permit is not granted.
                with durable_transaction(
                    db, transaction=scope.transaction, confirm=lambda conn: issuance.confirm_reservation_on(conn, reservation)
                ):
                    pass
                with pytest.raises(PayloadDurabilityError, match="Payload removal is refused") as refused:
                    owner.issue(reservation, issuance_id="refused")
                assert not isinstance(refused.value, PayloadCommitUnknown) and owner.unconfirmed is None
            finally:
                pair.standby_required(False)
            permit = owner.issue(reservation, issuance_id="positive")
            with db.read_only_connection() as conn:
                assert issuance.confirm_issuance_on(conn, permit)
            pair.require_standby_permit(permit)
            with patch.object(os, "unlink", wraps=os.unlink) as unlink:
                assert owner.dispatch(permit).physical_removals == 1
                with pytest.raises(PayloadLedgerError):
                    owner.dispatch(permit)
                unlink.assert_called_once()
            owner.join()
            assert not path.exists()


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
    """Name a standby after the last check of the settings, before COMMIT.

    A removal permit must fail before the body once a standby is named. The
    narrow settings race exercises a real loss after the commit was sent.
    """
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


@pytest.mark.parametrize(("phase", "disconnect"), [("DELETING", False), ("ISSUING", False), ("ISSUING", True)])
def test_postgresql_authority_commit_cancel_never_unlinks(pair: _Pair, tmp_path: Path, phase: str, disconnect: bool) -> None:
    member = issuance.PurgeMember("work", _KEY, 1)
    with LandscapeDB.from_url(pair.url) as db:
        binding = provision_payload_root(db, tmp_path / "payload")
        path = _canonical(binding)
        with _scope(db, binding) as scope:
            owner = effects.PayloadIssuer(scope, storage=effects.StorageProfile.LOCAL, epoch_id="epoch", local=_local(scope))
            if phase == "DELETING":
                with scope.transaction() as conn:
                    _plan(conn, binding, member)
            else:
                reservation = reserve_for_test(db, binding, owner.epoch, sha256=_KEY)
            pair.replicate()
            pair.pause()
            with patch.object(os, "unlink", wraps=os.unlink) as unlink:
                if phase == "DELETING":
                    # The reservation permits nothing. Its commit is durable on the
                    # primary, and the interrupted standby wait is not reported.
                    with (
                        _interrupt_commit(db, pair, disconnect=disconnect),
                        durable_transaction(
                            db, transaction=scope.transaction, confirm=lambda conn: issuance.confirm_reservation_on(conn, reservation)
                        ) as conn,
                    ):
                        reservation = issuance.reserve_on(conn, binding, owner.epoch, member, planner_id="planner", revision=1)
                        assert conn.execute(work.update().where(work.c.work_id == member.work_id).values(state="ADMITTED")).rowcount == 1
                    pair.standby_required(True)
                    try:
                        with pytest.raises(PayloadDurabilityError, match="Payload removal is refused"):
                            owner.issue(reservation, issuance_id="refused")
                    finally:
                        pair.standby_required(False)
                else:
                    with _interrupt_commit(db, pair, disconnect=disconnect), pytest.raises(PayloadCommitUnknown) as unknown:
                        owner.issue(reservation, issuance_id="pending")
                    assert isinstance(unknown.value.__cause__, PayloadDurabilityError)
                    assert "Payload removal is refused" in str(unknown.value.__cause__)
                # Even a fresh transaction can see an exact local result for a
                # commit which the surviving standby never received.
                pending = owner.unconfirmed
                with db.read_only_connection() as conn:
                    assert issuance.confirm_reservation_on(conn, reservation)
                    if phase == "ISSUING":
                        assert pending is not None and issuance.confirm_issuance_on(conn, pending)
                    else:
                        assert pending is None and conn.execute(select(permits)).first() is None
                if pending is not None:
                    with pytest.raises(PayloadLedgerError):
                        owner.dispatch(pending)
                owner.join()
                unlink.assert_not_called()
            assert path.read_bytes() == _BYTES

    pair.promote()
    with LandscapeDB.from_url(pair.url, create_tables=False, read_only=True) as survivor, survivor.read_only_connection() as conn:
        assert conn.exec_driver_sql("SHOW cluster_name").scalar_one() == "promoted"
        assert conn.exec_driver_sql("SELECT pg_is_in_recovery()").scalar_one() is False
        assert issuance.confirm_epoch_on(conn, owner.epoch)
        assert issuance.confirm_reservation_on(conn, reservation) is (phase == "ISSUING")
        if pending is not None:
            assert not issuance.confirm_issuance_on(conn, pending)
        else:
            assert conn.execute(select(reservations)).first() is None
        assert conn.execute(select(permits)).first() is None
    with patch.object(os, "unlink", wraps=os.unlink) as unlink:
        if pending is not None:
            with pytest.raises(PayloadLedgerError):
                owner.dispatch(pending)
        unlink.assert_not_called()
    assert path.read_bytes() == _BYTES
