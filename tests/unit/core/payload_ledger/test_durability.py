"""A stable payload operation returns only after exact, independent confirmation."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, event

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.lease_deadlines import DeadlineKey, DeadlineKind, LeaseDeadlineExpiredError, record_issued_deadline
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger.durability import (
    PayloadCommitUnknown,
    PayloadDurabilityError,
    _CommitRoute,
    _postgres_route,
    durable_transaction,
)
from elspeth.core.payload_ledger.liveness import LockMode
from elspeth.core.payload_ledger.provisioning import provision_payload_root
from tests.unit.core.payload_ledger.test_arbitration import limits

_INSERT = "INSERT INTO stable_cases VALUES (11, 'ns', 4, 'sealed')"


def create_cases(db: LandscapeDB) -> None:
    with db.write_connection() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE stable_cases (operation_id INTEGER PRIMARY KEY, namespace TEXT, generation INTEGER, disposition TEXT)"
        )


def exact_readback(conn: Connection) -> bool:
    return (
        conn.exec_driver_sql(
            "SELECT disposition FROM stable_cases WHERE operation_id=11 AND namespace='ns' AND generation=4"
        ).scalar_one_or_none()
        == "sealed"
    )


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(f"sqlite:///{tmp_path}/authority.db") as db:
        create_cases(db)
        yield db


class DurabilityCases:
    @pytest.mark.parametrize("mode", [LockMode.SHARED, LockMode.EXCLUSIVE])
    def test_arbitration_confirmation_outlasts_the_writers_budget(self, ledger_db: LandscapeDB, tmp_path: Path, mode: LockMode) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "root")
        owners: list[Connection] = []
        reads: list[Connection] = []

        def readback(conn: Connection) -> bool:
            assert owners[0].closed and conn is not owners[0] and conn.in_transaction()
            reads.append(conn)
            return exact_readback(conn)

        with (
            patch.object(arbitration, "monotonic", return_value=10.0) as clock,
            arbitration.arbitrate(
                ledger_db, binding, mode, limits=limits(), deadline=20.0, owner_id="cleanup" if mode is LockMode.EXCLUSIVE else None
            ) as scope,
        ):
            with durable_transaction(
                ledger_db, transaction=partial(scope.transaction, before_binding=owners.append), confirm=readback
            ) as conn:
                conn.exec_driver_sql(_INSERT)
                # The writer's budget ends before COMMIT. Only the read can decide the commit.
                clock.return_value = 20.0
            assert len(owners) == 1 and len(reads) == 1
            # Leave the scope inside the confirmation's own budget.
            clock.return_value = 10.0

    @pytest.mark.parametrize("mode", [LockMode.SHARED, LockMode.EXCLUSIVE])
    def test_arbitration_confirmation_deadline_is_an_unknown_commit(self, ledger_db: LandscapeDB, tmp_path: Path, mode: LockMode) -> None:
        binding = provision_payload_root(ledger_db, tmp_path / "root")
        owners: list[Connection] = []
        reads: list[Connection] = []
        ended = 20.0 + limits().confirmation_timeout_ms / 1000

        def readback(conn: Connection) -> bool:
            assert owners[0].closed and conn is not owners[0] and conn.in_transaction()
            reads.append(conn)
            found = exact_readback(conn)
            clock.return_value = ended
            return found

        with (
            patch.object(arbitration, "monotonic", return_value=10.0) as clock,
            pytest.raises(PayloadCommitUnknown) as unknown,
            arbitration.arbitrate(
                ledger_db, binding, mode, limits=limits(), deadline=20.0, owner_id="cleanup" if mode is LockMode.EXCLUSIVE else None
            ) as scope,
            durable_transaction(ledger_db, transaction=partial(scope.transaction, before_binding=owners.append), confirm=readback) as conn,
        ):
            conn.exec_driver_sql(_INSERT)
            clock.return_value = 20.0
        assert isinstance(unknown.value.__cause__, arbitration.PayloadDeadlineError)
        assert len(owners) == 1 and len(reads) == 1
        with ledger_db.read_only_connection() as check:
            assert exact_readback(check)

    def test_uses_the_supplied_transaction_and_rechecks_exact_committed_state(self, ledger_db: LandscapeDB) -> None:
        order: list[str] = []
        writer: list[Connection] = []

        @contextmanager
        def arbitrate() -> Iterator[Connection]:
            with ledger_db.write_connection() as connection:
                order.append("arbitrate")
                writer.append(connection)
                yield connection
            order.append("closed")

        def readback(conn: Connection) -> bool:
            assert writer[0].closed
            assert conn is not writer[0] and conn.in_transaction()
            order.append("readback")
            return exact_readback(conn)

        with durable_transaction(ledger_db, transaction=arbitrate, confirm=readback) as conn:
            assert conn is writer[0]
            conn.exec_driver_sql(_INSERT)
            order.append("write")
        assert order == ["arbitrate", "write", "closed", "readback"]

    @pytest.mark.parametrize(
        "wrong",
        [
            "12, 'ns', 4, 'sealed'",
            "11, 'another', 4, 'sealed'",
            "11, 'ns', 5, 'sealed'",
            "11, 'ns', 4, 'pending'",
        ],
    )
    def test_unrelated_visible_row_is_not_confirmation(self, ledger_db: LandscapeDB, wrong: str) -> None:
        with pytest.raises(PayloadCommitUnknown), durable_transaction(ledger_db, confirm=exact_readback) as conn:
            conn.exec_driver_sql(f"INSERT INTO stable_cases VALUES ({wrong})")
        with ledger_db.connection() as conn:
            assert conn.exec_driver_sql("SELECT COUNT(*) FROM stable_cases").scalar_one() == 1

    def test_unknown_on_failed_readback(self, ledger_db: LandscapeDB) -> None:
        def unavailable(conn: Connection) -> bool:
            assert exact_readback(conn)
            raise OSError("lost confirmation")

        with pytest.raises(PayloadCommitUnknown) as unknown, durable_transaction(ledger_db, confirm=unavailable) as conn:
            conn.exec_driver_sql(_INSERT)
        assert isinstance(unknown.value.__cause__, OSError)

    def test_body_error_propagates_without_readback(self, ledger_db: LandscapeDB) -> None:
        def forbidden(conn: Connection) -> bool:
            pytest.fail("must not confirm a rolled-back operation")

        with pytest.raises(ValueError, match="cancel body"), durable_transaction(ledger_db, confirm=forbidden) as conn:
            conn.exec_driver_sql(_INSERT)
            raise ValueError("cancel body")
        with ledger_db.connection() as conn:
            assert not exact_readback(conn)
        with durable_transaction(ledger_db, confirm=exact_readback) as conn:
            conn.exec_driver_sql(_INSERT)

    def test_caller_cannot_commit_partial_operation(self, ledger_db: LandscapeDB) -> None:
        with pytest.raises(PayloadDurabilityError), durable_transaction(ledger_db, confirm=exact_readback) as conn:
            conn.exec_driver_sql(_INSERT)
            conn.commit()
        with ledger_db.connection() as conn:
            assert not exact_readback(conn)

    def test_expired_precommit_deadline_remains_a_known_rollback(self, ledger_db: LandscapeDB) -> None:
        with pytest.raises(LeaseDeadlineExpiredError), durable_transaction(ledger_db, confirm=exact_readback) as conn:
            conn.exec_driver_sql(_INSERT)
            record_issued_deadline(
                conn,
                key=DeadlineKey(DeadlineKind.ITEM, ("case",)),
                expires_at=read_landscape_decision_time(conn) - timedelta(seconds=1),
                window_seconds=5,
            )
        with ledger_db.connection() as conn:
            assert not exact_readback(conn)
        with durable_transaction(ledger_db, confirm=exact_readback) as conn:
            conn.exec_driver_sql(_INSERT)

    def test_read_only_transaction_cannot_issue_authority(self, ledger_db: LandscapeDB) -> None:
        with (
            pytest.raises(PayloadDurabilityError),
            durable_transaction(ledger_db, transaction=ledger_db.connection, confirm=exact_readback),
        ):
            pytest.fail("read-only transaction reached body")


class TestSQLiteDurability(DurabilityCases):
    """Exercise the same writer and confirmation contract as the PostgreSQL suite."""


def test_unqualified_pool_reuse_is_refused_before_work(ledger_db: LandscapeDB) -> None:
    @event.listens_for(ledger_db.engine, "checkout")
    def plant(dbapi: Any, record: object, proxy: object) -> None:
        dbapi.execute("PRAGMA synchronous=NORMAL")

    with pytest.raises(PayloadDurabilityError, match="FULL"), durable_transaction(ledger_db, confirm=exact_readback):
        pytest.fail("unqualified connection reached body")


def test_wrong_engine_is_refused(ledger_db: LandscapeDB) -> None:
    with (
        LandscapeDB.in_memory() as other,
        pytest.raises(PayloadDurabilityError),
        durable_transaction(ledger_db, transaction=other.write_connection, confirm=exact_readback),
    ):
        pytest.fail("wrong engine reached body")


def test_truthy_non_boolean_is_not_confirmation(ledger_db: LandscapeDB) -> None:
    def invalid(conn: Connection) -> Any:
        return int(exact_readback(conn))

    with pytest.raises(PayloadCommitUnknown), durable_transaction(ledger_db, confirm=invalid) as conn:
        conn.exec_driver_sql(_INSERT)


def test_confirmation_must_read_the_given_connection(ledger_db: LandscapeDB) -> None:
    with pytest.raises(PayloadCommitUnknown), durable_transaction(ledger_db, confirm=lambda conn: True) as conn:
        conn.exec_driver_sql(_INSERT)


@pytest.mark.parametrize("factory", ["memory", "file"])
def test_guard_installed_by_all_constructors(factory: str, tmp_path: Path) -> None:
    with LandscapeDB.in_memory() if factory == "memory" else LandscapeDB(f"sqlite:///{tmp_path}/landscape.db") as db:
        create_cases(db)
        with durable_transaction(db, confirm=exact_readback) as conn:
            conn.exec_driver_sql(_INSERT)


def test_arbitration_transaction_with_before_binding_callback(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    from time import monotonic

    binding = provision_payload_root(ledger_db, tmp_path / "root")
    opened: list[Connection] = []

    def confirm(reader: Connection) -> bool:
        assert reader.exec_driver_sql("PRAGMA query_only").scalar_one() == 1
        assert reader.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == limits().lock_timeout_ms
        return exact_readback(reader)

    with arbitration.arbitrate(ledger_db, binding, LockMode.SHARED, limits=limits(), deadline=monotonic() + 10) as scope:
        opener = partial(scope.transaction, before_binding=opened.append)
        with durable_transaction(scope.db, transaction=opener, confirm=confirm) as conn:
            assert opened == [conn]
            conn.exec_driver_sql(_INSERT)
    with ledger_db.connection() as conn:
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000


@pytest.mark.parametrize("committed", [True, False])
def test_lost_reply_requires_an_exact_durable_operation(ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch, committed: bool) -> None:
    from sqlalchemy.exc import DBAPIError

    original = ledger_db.engine.dialect.do_commit
    attempted = False

    def lose_reply(raw: Any) -> None:
        nonlocal attempted
        if attempted:
            original(raw)
            return
        attempted = True
        if committed:
            original(raw)
        raise DBAPIError(None, None, ConnectionResetError(), connection_invalidated=True)

    monkeypatch.setattr(ledger_db.engine.dialect, "do_commit", lose_reply)
    if committed:
        with durable_transaction(ledger_db, confirm=exact_readback) as conn:
            conn.exec_driver_sql(_INSERT)
    else:
        with pytest.raises(PayloadCommitUnknown), durable_transaction(ledger_db, confirm=exact_readback) as conn:
            conn.exec_driver_sql(_INSERT)
    assert attempted
    with ledger_db.connection() as conn:
        assert exact_readback(conn) is committed


def test_postcommit_delivery_failure_is_not_swallowed(ledger_db: LandscapeDB) -> None:
    @contextmanager
    def postcommit_failure() -> Iterator[Connection]:
        with ledger_db.write_connection() as conn:
            yield conn
        raise OSError("journal delivery failed")

    with (
        pytest.raises(PayloadCommitUnknown) as unknown,
        durable_transaction(ledger_db, transaction=postcommit_failure, confirm=exact_readback) as conn,
    ):
        conn.exec_driver_sql(_INSERT)
    assert isinstance(unknown.value.__cause__, OSError)
    with ledger_db.connection() as conn:
        assert exact_readback(conn)


@pytest.mark.parametrize(
    ("fsync", "pages", "level", "standby", "recovery", "expected"),
    [
        ("on", "on", "on", "", False, _CommitRoute.POSTGRES_LOCAL),
        ("on", "on", "local", "", False, _CommitRoute.POSTGRES_LOCAL),
        ("on", "on", "on", "ANY 1 (a,b)", False, _CommitRoute.POSTGRES_SYNCHRONOUS),
        ("on", "on", "remote_apply", "*", False, _CommitRoute.POSTGRES_SYNCHRONOUS),
        ("on", "on", "local", "*", False, _CommitRoute.UNQUALIFIED),
        ("on", "on", "remote_write", "*", False, _CommitRoute.UNQUALIFIED),
        ("on", "on", "off", "", False, _CommitRoute.UNQUALIFIED),
        ("off", "on", "on", "", False, _CommitRoute.UNQUALIFIED),
        ("on", "off", "on", "", False, _CommitRoute.UNQUALIFIED),
        ("on", "on", "on", "", True, _CommitRoute.UNQUALIFIED),
        ("on", "on", "on", "", 0, _CommitRoute.UNQUALIFIED),
        ("on", "on", "on", None, False, _CommitRoute.UNQUALIFIED),
        ("on", "on", "unknown", "", False, _CommitRoute.UNQUALIFIED),
    ],
)
def test_postgres_route_classification(
    fsync: str, pages: str, level: str, standby: str | None, recovery: object, expected: _CommitRoute
) -> None:
    assert _postgres_route(fsync, pages, level, standby, recovery) is expected
