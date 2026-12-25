"""Stable payload commits on a disposable PostgreSQL authority."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import Connection, create_engine, event, make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_arbitration import limits
from tests.unit.core.payload_ledger.test_durability import _INSERT, DurabilityCases, create_cases, exact_readback

from elspeth.core.landscape.database import WRITE_INTENT_OPTION, LandscapeDB
from elspeth.core.payload_ledger import arbitration, durability
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown, PayloadDurabilityError, _CommitRoute, durable_transaction
from elspeth.core.payload_ledger.liveness import LockMode
from elspeth.core.payload_ledger.provisioning import provision_payload_root

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str, tmp_path: Path) -> Iterator[LandscapeDB]:
    schema = f"durability_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema} -cstatement_timeout=12000"})
    with LandscapeDB.from_url(
        url.render_as_string(hide_password=False),
        pool_size=1,
        max_overflow=0,
        dump_to_jsonl=True,
        dump_to_jsonl_path=str(tmp_path / "journal.jsonl"),
    ) as db:
        create_cases(db)
        yield db


class TestPostgresDurability(DurabilityCases):
    """Check the shared readback and rollback contract."""


def test_fresh_read_only_confirmation_has_a_budget_of_its_own(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    binding = provision_payload_root(ledger_db, tmp_path / "root")

    def confirm(reader: Connection) -> bool:
        assert writer.closed and reader is not writer and reader.in_transaction()
        assert reader.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on"
        assert reader.exec_driver_sql("SHOW lock_timeout").scalar_one() == "80ms"
        # The confirmation budget of 1 s limits the waiting. The statement itself keeps its whole limit.
        assert reader.exec_driver_sql("SHOW statement_timeout").scalar_one() == "2s"
        assert reader.exec_driver_sql("SHOW idle_in_transaction_session_timeout").scalar_one() == "3s"
        return exact_readback(reader)

    with (
        patch.object(arbitration, "monotonic", return_value=10.0) as clock,
        arbitration.arbitrate(ledger_db, binding, LockMode.EXCLUSIVE, limits=limits(), deadline=20.0, owner_id="cleanup") as scope,
        durable_transaction(ledger_db, transaction=scope.transaction, confirm=confirm) as writer,
    ):
        assert writer.exec_driver_sql("SHOW statement_timeout").scalar_one() == "2s"
        writer.exec_driver_sql(_INSERT)
        # Nothing is left of the writer's budget when its commit is confirmed.
        clock.return_value = 20.5
    with ledger_db.connection() as check:
        assert check.exec_driver_sql("SHOW statement_timeout").scalar_one() == "12s"
        assert exact_readback(check)


def test_only_final_commit_is_exempt_after_journal_and_deadline_work(ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from elspeth.core.landscape.database_clock import read_landscape_decision_time
    from elspeth.core.landscape.journal import LandscapeJournal
    from elspeth.core.landscape.lease_deadlines import DeadlineKey, DeadlineKind, record_issued_deadline

    observed: list[str] = []
    prepare = LandscapeJournal._prepare_commit

    def check_journal(journal: LandscapeJournal, connection: Connection) -> None:
        prepare(journal, connection)
        if connection is conn:
            assert connection.exec_driver_sql("SHOW statement_timeout").scalar_one() == "5s"
            observed.append("journal")

    monkeypatch.setattr(LandscapeJournal, "_prepare_commit", check_journal)

    def observe(connection: Connection, cursor: object, statement: str, params: object, context: object, many: bool) -> None:
        observed.append(statement)

    with durable_transaction(ledger_db, confirm=exact_readback) as conn:
        event.listen(conn, "after_cursor_execute", observe)
        backend = conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
        conn.exec_driver_sql("SET LOCAL statement_timeout = 5000")
        conn.exec_driver_sql(_INSERT)
        assert conn.exec_driver_sql("SHOW statement_timeout").scalar_one() == "5s"
        record_issued_deadline(
            conn,
            key=DeadlineKey(DeadlineKind.ITEM, ("case",)),
            expires_at=read_landscape_decision_time(conn) + timedelta(seconds=30),
            window_seconds=30,
        )
    assert observed[-1] == "SET LOCAL statement_timeout = '0ms'"
    assert observed.count("SET LOCAL statement_timeout = '0ms'") == 1
    assert any("clock_timestamp" in statement for statement in observed[observed.index("journal") + 1 : -1])
    with ledger_db.write_connection() as reused:
        assert reused.exec_driver_sql("SELECT pg_backend_pid()").scalar_one() == backend
        assert reused.exec_driver_sql("SHOW statement_timeout").scalar_one() == "12s"
        assert exact_readback(reused)


def test_raw_cursor_checks_exactly_one_current_route(ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    with ledger_db.write_connection() as conn, conn.connection.driver_connection.cursor() as cursor:
        durability.require_postgres_cursor(cursor)
        conn.exec_driver_sql("SET LOCAL synchronous_commit = off")
        with pytest.raises(PayloadDurabilityError):
            durability.require_postgres_cursor(cursor)
        conn.exec_driver_sql("SET LOCAL synchronous_commit = on")
        sql = durability.POSTGRES_DURABILITY_SQL
        for wrong in (sql + " WHERE false", sql + " UNION ALL " + sql, "SELECT 1"):
            with monkeypatch.context() as changed:
                changed.setattr(durability, "POSTGRES_DURABILITY_SQL", wrong)
                with pytest.raises(PayloadDurabilityError):
                    durability.require_postgres_cursor(cursor)


def test_autocommit_cannot_supply_a_stable_operation(ledger_db: LandscapeDB) -> None:
    @contextmanager
    def autocommit() -> Iterator[Connection]:
        with ledger_db.engine.connect() as conn:
            conn.execution_options(isolation_level="AUTOCOMMIT", **{WRITE_INTENT_OPTION: True})
            with conn.begin():
                yield conn

    with pytest.raises(PayloadDurabilityError), durable_transaction(ledger_db, transaction=autocommit, confirm=exact_readback):
        pytest.fail("SQLAlchemy logical transaction did not open a physical transaction")


def test_relaxed_last_statement_refuses_the_commit(ledger_db: LandscapeDB) -> None:
    with pytest.raises(PayloadDurabilityError), durable_transaction(ledger_db, confirm=exact_readback) as conn:
        conn.exec_driver_sql(_INSERT)
        conn.exec_driver_sql("SET LOCAL synchronous_commit = off")
    with ledger_db.connection() as conn:
        assert not exact_readback(conn)
        assert conn.exec_driver_sql("SHOW synchronous_commit").scalar_one() == "on"
        assert conn.exec_driver_sql("SHOW statement_timeout").scalar_one() == "12s"


def test_unqualified_route_refuses_to_enter_work(ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(durability, "_postgres_route", lambda *args: _CommitRoute.UNQUALIFIED)
    with pytest.raises(PayloadDurabilityError), durable_transaction(ledger_db, confirm=exact_readback):
        pytest.fail("unqualified route reached body")


def test_even_visible_exact_local_readback_is_insufficient_after_route_change(
    ledger_db: LandscapeDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    classify = durability._postgres_route

    def changed(*args: object) -> _CommitRoute:
        if committed:
            return _CommitRoute.UNQUALIFIED
        return classify(*args)

    committed = False

    @event.listens_for(ledger_db.engine, "checkin")
    def observe(dbapi: object, record: object) -> None:
        nonlocal committed
        committed = True

    monkeypatch.setattr(durability, "_postgres_route", changed)
    with pytest.raises(PayloadCommitUnknown), durable_transaction(ledger_db, confirm=exact_readback) as conn:
        conn.exec_driver_sql(_INSERT)
    with ledger_db.connection() as conn:
        assert exact_readback(conn)
