"""PostgreSQL preference, namespace waits and timeout restoration."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import Connection, create_engine, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_arbitration import ArbitrationCases, limits, writer
from tests.unit.core.payload_ledger.test_arbitration import supplied_binding as supplied_binding

from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_namespaces_table
from elspeth.core.payload_ledger import arbitration
from elspeth.core.payload_ledger.liveness import LockMode

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"ledger_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:
        yield db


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
    def test_remaining_budget_after_holder_is_respected(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        budget = replace(limits(), lock_timeout_ms=1000)
        with (
            patch.object(arbitration, "monotonic", return_value=10.0) as clock,
            arbitration.arbitrate(ledger_db, binding, LockMode.SHARED, limits=budget, deadline=20.0) as scope,
        ):

            def take_holder(conn: Connection) -> None:
                assert _settings(conn)["lock_timeout"] == 1000
                clock.return_value = 19.5

            with scope.transaction(before_binding=take_holder) as conn:
                settings = _settings(conn)
                assert 0 < settings["lock_timeout"] <= 500
                assert settings["lock_timeout"] < settings["statement_timeout"]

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

        with writer(ledger_db, binding) as scope:
            if fail:
                with pytest.raises(ValueError, match="decision rejected"), scope.transaction(before_binding=before_binding):
                    pytest.fail("unexpected decision")
            else:
                with scope.transaction(before_binding=before_binding) as conn:
                    assert _settings(conn) == expected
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

        with ThreadPoolExecutor(max_workers=1) as pool, writer(ledger_db, binding) as scope:
            future = pool.submit(hold_namespace)
            try:
                assert ready.wait(20)
                with pytest.raises(arbitration.PayloadContentionError), scope.transaction():
                    pytest.fail("row still locked")
            finally:
                finish.set()
                future.result()
            with scope.transaction() as available:
                assert available.in_transaction()
