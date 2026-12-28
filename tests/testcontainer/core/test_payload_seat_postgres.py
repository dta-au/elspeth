"""Seat transitions and contention on disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue

import pytest
from sqlalchemy import select
from tests.fixtures import payload_postgres
from tests.testcontainer.core.test_coordination_deadline_finalization_postgres import _wait_for_blocker
from tests.unit.core.payload_ledger.test_seat import _WINDOW, SeatCases, _admit, _export, _terminal

from elspeth.contracts.errors import RunLeadershipLostError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import run_coordination_table

pytestmark = pytest.mark.testcontainer
postgres_url = payload_postgres.postgres_url
ledger_db = payload_postgres.ledger_db


class TestPostgresSeat(SeatCases):
    """Exercise shared run leadership cases on PostgreSQL."""

    def test_export_renewal_rechecks_after_waiting_for_the_seat(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        _, leader = _admit(ledger_db, tmp_path)
        _terminal(ledger_db, leader)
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
