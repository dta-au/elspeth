"""PostgreSQL Admission checks on isolated schemas."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import Connection, event, select
from tests.fixtures import payload_postgres
from tests.fixtures.run_payload_admission import _RUN, staged
from tests.helpers.payload_headers import _header, _seat
from tests.unit.core.payload_ledger.test_admission import AdmissionCases

from elspeth.contracts.payload_admission import AuditOnlyAdmission, PayloadAdmissionError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.admission import admit_run_on

pytestmark = pytest.mark.testcontainer
ledger_db = payload_postgres.ledger_db
postgres_url = payload_postgres.postgres_url


class TestPostgresAdmission(AdmissionCases):
    """Use the same evidence checks as SQLite."""


@pytest.mark.parametrize("first_mode", ["RUNNABLE", "AUDIT_ONLY"])
def test_competing_first_header_cannot_change_mode(ledger_db: LandscapeDB, tmp_path: Path, first_mode: str) -> None:
    request = staged(ledger_db, tmp_path).admission
    coordinator = RunCoordinationRepository(ledger_db.engine)
    competing = Event()
    first, second = (request, AuditOnlyAdmission()) if first_mode == "RUNNABLE" else (AuditOnlyAdmission(), request)

    def compete() -> None:
        with ledger_db.write_connection() as conn:

            @event.listens_for(conn, "before_cursor_execute")
            def observe(connection: Connection, cursor: object, statement: str, params: object, context: object, many: bool) -> None:
                if "pg_advisory_xact_lock" in statement:
                    competing.set()

            with admit_run_on(conn, run_id=_RUN, admission=second, permit=None):
                pytest.fail("admitted the competing mode")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with ledger_db.write_connection() as conn, admit_run_on(conn, run_id=_RUN, admission=first, permit=None) as result:
            _header(conn, result, permit=None)
            _seat(conn, coordinator)
            loser = pool.submit(compete)
            assert competing.wait(20)
        with pytest.raises(PayloadAdmissionError, match="mismatched"):
            loser.result()
    with ledger_db.read_only_connection() as conn:
        assert conn.execute(select(runs.c.run_id, runs.c.payload_mode)).one() == (_RUN, first_mode)
        assert conn.scalars(select(seats.c.leader_epoch)).all() == [1]
