"""PostgreSQL Authority checks on isolated schemas."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import Connection, event, select
from tests.fixtures import payload_postgres
from tests.fixtures.run_payload_admission import _PERMIT, _RUN, staged
from tests.helpers.payload_headers import admit_header_on
from tests.unit.core.payload_ledger.test_authority import AuthorityCases

from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.run_coordination_repository import RunCoordinationRepository
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.admission import admit_run_on

pytestmark = pytest.mark.testcontainer
ledger_db = payload_postgres.ledger_db
postgres_url = payload_postgres.postgres_url


class TestPostgresAuthority(AuthorityCases):
    """Use the same evidence checks as SQLite."""


@pytest.mark.parametrize("change", ["none", "request", "owner", "permit"])
def test_first_admission_rechecks_committed_winner(ledger_db: LandscapeDB, tmp_path: Path, change: str) -> None:
    original = staged(ledger_db, tmp_path, permit=_PERMIT).admission
    permit = replace(_PERMIT, permit_epoch=4) if change == "permit" else _PERMIT
    stage = replace(original.staging, worker_id="other" if change == "owner" else original.staging.worker_id, staging_permit=permit)
    contender = replace(original, staging=stage, request_id="another" if change == "request" else original.request_id)
    coord = RunCoordinationRepository(ledger_db.engine)
    waiting = Event()

    def retry() -> str | None:
        with ledger_db.write_connection() as second:

            @event.listens_for(second, "before_cursor_execute")
            def observe(connection: Connection, cursor: object, statement: str, params: object, context: object, many: bool) -> None:
                if "pg_advisory_xact_lock" in statement:
                    waiting.set()

            with admit_run_on(second, run_id=_RUN, admission=contender, permit=permit) as result:
                assert result.existing
                return result.admission_hash

    with ThreadPoolExecutor(max_workers=1) as pool:
        with ledger_db.write_connection() as conn:
            leader = admit_header_on(conn, coord, original)
            assert leader is not None
            future = pool.submit(retry)
            assert waiting.wait(20)
        if change == "none":
            assert future.result() == original.fingerprint()
        else:
            with pytest.raises(PayloadAdmissionError):
                future.result()
    with ledger_db.read_only_connection() as reader:
        assert reader.scalars(select(runs.c.payload_admission_hash)).all() == [original.fingerprint()]
        assert reader.scalars(select(workers.c.worker_id)).all() == [leader.worker_id]


def test_rewritten_owner_aborts_header(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    request = staged(ledger_db, tmp_path).admission
    coord = RunCoordinationRepository(ledger_db.engine)
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("""CREATE FUNCTION change_owner() RETURNS trigger AS $$
        BEGIN NEW.payload_inputs_json := '["other","request",[]]'; RETURN NEW; END; $$ LANGUAGE plpgsql""")
        conn.exec_driver_sql("CREATE TRIGGER change_owner BEFORE INSERT ON runs FOR EACH ROW EXECUTE FUNCTION change_owner()")
    with pytest.raises(PayloadAdmissionError, match="mismatched"), ledger_db.write_connection() as conn:
        admit_header_on(conn, coord, request)
    with ledger_db.read_only_connection() as conn:
        assert conn.execute(select(runs)).all() == []
        assert conn.execute(select(workers)).all() == []
