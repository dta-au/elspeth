"""Source inheritance on PostgreSQL, including a waiting reader and a concurrent mark."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import Connection, create_engine, event, func, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_admission import _reserve
from tests.unit.core.payload_ledger.test_inheritance import InheritanceCases, _mark, _source
from tests.unit.core.payload_ledger.test_retirement import _finish
from tests.unit.engine.orchestrator.test_replay_payload_authority import (
    exercise_promoted_child,
    exercise_replayed_calls,
    exercise_replayed_descriptors,
)

from elspeth.contracts.enums import RunMode
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_pins_table
from elspeth.core.payload_ledger.inheritance import prepare_source_pin

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def schema_url(postgres_url: str) -> str:
    schema = f"ledger_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    return url.render_as_string(hide_password=False)


@pytest.fixture
def ledger_db(schema_url: str) -> Iterator[LandscapeDB]:
    with LandscapeDB.from_url(schema_url) as db:
        yield db


class TestSourceInheritancePostgres(InheritanceCases):
    """Use a fresh schema per decision on an isolated PostgreSQL target."""


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_promoted_child_after_source_mark(schema_url: str, tmp_path: Path, mode: RunMode) -> None:
    exercise_promoted_child(schema_url, tmp_path, mode)


@pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])
def test_replayed_calls_after_source_mark(schema_url: str, tmp_path: Path, mode: RunMode) -> None:
    exercise_replayed_calls(schema_url, tmp_path, mode)


def test_blob_descriptor_roles(schema_url: str, tmp_path: Path) -> None:
    exercise_replayed_descriptors(schema_url, tmp_path)


def test_prepare_rechecks_source_after_waiting_for_a_concurrent_mark(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    _finish(_source(ledger_db, tmp_path))
    target = _reserve(ledger_db, tmp_path)
    waiting: Queue[int] = Queue(maxsize=1)

    def record_pid(conn: Connection) -> None:
        waiting.put_nowait(conn.connection.driver_connection.info.backend_pid)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with ledger_db.write_connection() as writer:
            _mark(writer)
            blocker = writer.execute(select(func.pg_backend_pid())).scalar_one()
            event.listen(ledger_db.engine, "engine_connect", record_pid, once=True)
            reader = pool.submit(prepare_source_pin, ledger_db, admission=target, source_run_id="origin", mode=RunMode.REPLAY)
            waiter = waiting.get(timeout=20)
            deadline = monotonic() + 20
            while blocker not in writer.execute(select(func.pg_blocking_pids(waiter))).scalar_one():
                if reader.done() or monotonic() >= deadline:
                    pytest.fail("Source preparation did not wait for the marking transaction")
        with pytest.raises(PayloadLedgerError):
            reader.result()
    with ledger_db.read_only_connection() as conn:
        assert conn.scalar(select(payload_pins_table.c.pin_id)) is None
