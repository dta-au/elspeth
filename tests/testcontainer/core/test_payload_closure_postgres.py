"""Repeat the durable closure schedules on PostgreSQL with a fresh schema per case."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_closure import ClosureCases, X, _retired_stage, _start

from elspeth.contracts.payload_identity import PayloadBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import closure

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"closure_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:
        yield db


@pytest.fixture
def suppress_admission(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_admission() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_admission BEFORE UPDATE ON payload_work FOR EACH ROW WHEN (NEW.state='ADMITTED') EXECUTE FUNCTION skip_admission()"
        )


class TestPostgresClosure(ClosureCases):
    """Transactional closure, including recovery on an independent connection."""

    def test_two_planners_racing_for_one_version_have_one_winner(self, ledger_db: LandscapeDB, binding: PayloadBinding) -> None:
        with ledger_db.write_connection() as conn:
            _retired_stage(conn, binding, X)
        plan = _start(ledger_db, binding)
        ready = Barrier(2, timeout=30)

        def compete(worker: str) -> closure.ClosurePlan | None:
            with ledger_db.write_connection() as conn:
                ready.wait()
                try:
                    return closure.recover_closure_on(conn, binding, plan, planner_id=worker)
                except closure.PayloadClosureError as exc:
                    assert "is stale" in str(exc)
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            (winner,) = [result for result in pool.map(compete, ("one", "two")) if result is not None]
        assert winner.revision == plan.revision + 1
        with ledger_db.write_connection() as conn:
            assert closure.pending_closures_on(conn, binding) == (winner,)
