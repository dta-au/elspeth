"""PostgreSQL grant activation, closure, use pins and import handoff."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_pins import PinCases, make_share

from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_imports_table, payload_pins_table
from elspeth.core.payload_ledger.pins import accept_import_on, close_grant_on, require_grant_on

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


@pytest.fixture
def skip_member(ledger_db: LandscapeDB) -> None:
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION skip_member() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            "CREATE TRIGGER skip_member BEFORE INSERT ON payload_pin_members FOR EACH ROW "
            "WHEN (left(NEW.sha256,1) = 'b') EXECUTE FUNCTION skip_member()"
        )


class TestPinsPostgres(PinCases):
    """Apply the same exact evidence requirements to PostgreSQL."""


@pytest.mark.parametrize("operation", ["pin", "remint", "import"])
def test_concurrent_use_waits_for_close_and_rechecks_authority(ledger_db: LandscapeDB, tmp_path: Path, operation: str) -> None:
    share = make_share(ledger_db, tmp_path)
    with ledger_db.write_connection() as conn:
        grant = share.activate(conn).grant
        pin = share.issue(conn, grant)
    waiting: Queue[int] = Queue(maxsize=1)

    def admit_reader() -> None:
        with ledger_db.write_connection() as conn:
            waiting.put(conn.execute(select(func.pg_backend_pid())).scalar_one())
            if operation == "pin":
                share.issue(conn, grant, pin_id="second")
            elif operation == "remint":
                require_grant_on(conn, share.binding, grant)
            else:
                accept_import_on(conn, share.binding, grant, pin, import_id="import", destination_id="private", manifest_hash="d" * 64)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with ledger_db.write_connection() as writer:
            close_grant_on(writer, share.binding, grant, retirement_id="closing")
            reader = pool.submit(admit_reader)
            waiter = waiting.get(timeout=20)
            blocker = writer.execute(select(func.pg_backend_pid())).scalar_one()
            deadline = monotonic() + 20
            while blocker not in writer.execute(select(func.pg_blocking_pids(waiter))).scalar_one():
                if reader.done() or monotonic() >= deadline:
                    pytest.fail("Concurrent use did not wait for closure")
        with pytest.raises(PayloadLedgerError):
            reader.result()
    with ledger_db.read_only_connection() as check:
        assert check.scalars(select(payload_pins_table.c.pin_id)).all() == [pin.pin_id]
        assert check.scalar(select(payload_imports_table.c.import_id)) is None
