"""Seat transitions and contention on disposable PostgreSQL."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url, select
from tests.helpers.postgres_target import postgres_test_target
from tests.testcontainer.core.test_coordination_deadline_finalization_postgres import _wait_for_blocker
from tests.unit.core.payload_ledger.test_seat import _WINDOW, SeatCases, _admit, _export, _terminal

from elspeth.contracts.errors import RunLeadershipLostError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import run_coordination_table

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


class TestPostgresSeat(SeatCases):
    """Exercise shared run leadership cases on PostgreSQL."""

    def test_export_renewal_rechecks_after_waiting_for_the_seat(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader, marked=False)
        repo = RunCoordinationRepository(ledger_db.engine)
        token = _export(repo)
        pids: Queue[int] = Queue()

        def renew() -> None:
            with ledger_db.engine.connect() as reserved:
                with reserved.begin():
                    pids.put(reserved.exec_driver_sql("SELECT pg_backend_pid()").scalar_one())
                repo.renew_export_leadership(token=token, window_seconds=_WINDOW, reserved=reserved)

        seat = run_coordination_table.c
        with ThreadPoolExecutor(max_workers=1) as pool:
            with ledger_db.write_connection() as holder:
                holder.execute(select(seat.run_id).where(seat.run_id == token.run_id).with_for_update()).one()
                blocker = holder.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
                waiter = pool.submit(renew)
                _wait_for_blocker(ledger_db, waiter=pids.get(timeout=5), blocker=blocker)
                expiry = read_landscape_decision_time(holder)
                holder.execute(
                    run_coordination_table.update().where(seat.run_id == token.run_id).values(leader_heartbeat_expires_at=expiry)
                )
            with pytest.raises(RunLeadershipLostError):
                waiter.result(timeout=5)
        with ledger_db.read_only_connection() as conn:
            assert conn.scalar(select(seat.leader_heartbeat_expires_at).where(seat.run_id == token.run_id)) == expiry
