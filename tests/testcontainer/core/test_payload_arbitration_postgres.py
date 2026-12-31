"""PostgreSQL preference, namespace waits and timeout restoration."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from queue import Queue
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

import pytest
from sqlalchemy import Connection, select, text
from sqlalchemy.exc import OperationalError
from tests.fixtures import payload_postgres
from tests.helpers.payload_arbitration import limits, writer
from tests.helpers.payload_arbitration import supplied_binding as supplied_binding
from tests.unit.core.payload_ledger.test_arbitration import ArbitrationCases

from elspeth.contracts.payload_identity import PayloadBinding, PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_namespaces_table
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger.binding import recheck_payload_binding

pytestmark = pytest.mark.testcontainer


ledger_db = payload_postgres.ledger_db
postgres_url = payload_postgres.postgres_url


def _settings(conn: Connection) -> dict[str, int]:
    return dict(
        conn.exec_driver_sql(
            "SELECT name, setting::integer FROM pg_settings "
            "WHERE name IN ('lock_timeout', 'statement_timeout', 'idle_in_transaction_session_timeout')"
        )
        .tuples()
        .all()
    )


class TestPostgresArbitration(ArbitrationCases):
    @pytest.mark.parametrize("idle_ms", [3137, 3000, 60000, 3600000, 86400000, 2**31 - 1])
    def test_local_budgets_read_only_the_requested_settings(self, ledger_db: LandscapeDB, idle_ms: int) -> None:
        budget = replace(limits(), idle_timeout_ms=idle_ms)
        with ledger_db.engine.begin() as conn:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            with patch.object(conn, "exec_driver_sql", wraps=conn.exec_driver_sql) as queries:
                arbitration._set_local(conn, budget, monotonic() + 10)
            assert _settings(conn) == {
                "lock_timeout": budget.lock_timeout_ms,
                "statement_timeout": budget.statement_timeout_ms,
                "idle_in_transaction_session_timeout": idle_ms,
            }
            assert not any("pg_settings" in call.args[0] for call in queries.call_args_list)

    def test_local_budgets_reject_an_ineffective_setting(self, ledger_db: LandscapeDB) -> None:
        with ledger_db.engine.begin() as conn:
            execute = conn.exec_driver_sql

            def change_idle(statement: str, params: tuple[str, ...] | None = None) -> object:
                if "set_config('idle_in_transaction_session_timeout'" in statement:
                    assert params is not None
                    params = (*params[:2], "61s")
                return execute(statement, params)

            with (
                patch.object(conn, "exec_driver_sql", side_effect=change_idle),
                pytest.raises(PayloadLedgerError, match="budgets did not take effect"),
            ):
                arbitration._set_local(conn, limits(), monotonic() + 10)

    @pytest.mark.parametrize("cancel", [False, True], ids=["queued-timeout", "user-cancel"])
    def test_namespace_wait_cancellation(self, ledger_db: LandscapeDB, binding: PayloadBinding, cancel: bool) -> None:
        # The second waiter waits on the first waiter's tuple lock, then
        # on the holder's transaction. Each wait gets a fresh lock timeout.
        first_pid: Queue[int] = Queue()

        def announce(conn: Connection) -> None:
            first_pid.put(conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())

        def wait_for_namespace(*, first: bool) -> None:
            budget = replace(limits(), lock_timeout_ms=800 if first else 1200, statement_timeout_ms=1350)
            with arbitration._transaction(ledger_db, budget, monotonic() + 15) as conn:
                if first:
                    announce(conn)
                recheck_payload_binding(conn, binding)
                pytest.fail("namespace still locked")

        with ThreadPoolExecutor(max_workers=2) as pool, ledger_db.write_connection() as blocker:
            blocker.execute(select(payload_namespaces_table).with_for_update()).one()
            first = pool.submit(wait_for_namespace, first=True)
            pid = first_pid.get(timeout=10)
            blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
            while not blocker.scalar(blocked, {"pid": pid}):
                assert not first.done()
                sleep(0.01)
            if cancel:
                assert blocker.scalar(text("SELECT pg_cancel_backend(:pid)"), {"pid": pid})
                with pytest.raises(OperationalError) as cancelled:
                    first.result()
                assert cancelled.value.orig.diag.sqlstate == "57014"
                return
            second = pool.submit(wait_for_namespace, first=False)
            for waiter, code in ((first, "55P03"), (second, "57014")):
                with pytest.raises(arbitration.PayloadContentionError) as failure:
                    waiter.result()
                cause = failure.value.__cause__
                assert isinstance(cause, OperationalError)
                assert cause.orig.diag.sqlstate == code

    def test_non_lock_statement_timeout_is_not_contention(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        budget = replace(limits(), statement_timeout_ms=250)
        with (
            pytest.raises(OperationalError) as failure,
            arbitration._transaction(ledger_db, budget, monotonic() + 10) as conn,
        ):
            conn.exec_driver_sql("SELECT pg_sleep(2)")
        assert failure.value.orig.diag.sqlstate == "57014"

    def test_remaining_budget_limits_lock_wait(self, ledger_db: LandscapeDB) -> None:
        with (
            patch.object(arbitration, "monotonic", return_value=19.5),
            arbitration._transaction(ledger_db, replace(limits(), lock_timeout_ms=1000), 20.0) as conn,
        ):
            settings = _settings(conn)
            assert 0 < settings["lock_timeout"] < settings["statement_timeout"] <= 500

    @pytest.mark.parametrize("fail", [False, True])
    def test_limits_local_on_same_backend(self, ledger_db: LandscapeDB, binding: PayloadBinding, fail: bool) -> None:
        with ledger_db.connection() as before:
            original = _settings(before)
            pid = before.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
        expected = {
            "lock_timeout": limits().lock_timeout_ms,
            "statement_timeout": limits().statement_timeout_ms,
            "idle_in_transaction_session_timeout": limits().idle_timeout_ms,
        }
        assert original != expected

        def before_binding(conn: Connection) -> None:
            assert _settings(conn) == expected
            if fail:
                raise ValueError("decision rejected")

        if fail:
            with pytest.raises(ValueError, match="decision rejected"), writer(ledger_db, binding) as conn:
                before_binding(conn)
        else:
            with writer(ledger_db, binding) as conn:
                before_binding(conn)
                assert conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one() == pid
        with ledger_db.connection() as after:
            assert after.exec_driver_sql("SELECT pg_backend_pid()").scalar_one() == pid
            assert _settings(after) == original

    def test_namespace_contention_then_fresh_arbitration(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        ready, finish = Event(), Event()

        def hold_namespace() -> None:
            with ledger_db.write_connection() as blocker:
                blocker.execute(select(payload_namespaces_table).with_for_update()).one()
                ready.set()
                assert finish.wait(20)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(hold_namespace)
            try:
                assert ready.wait(20)
                with pytest.raises(arbitration.PayloadContentionError), writer(ledger_db, binding):
                    pytest.fail("row still locked")
            finally:
                finish.set()
                future.result()
            with writer(ledger_db, binding) as available:
                assert available.in_transaction()
