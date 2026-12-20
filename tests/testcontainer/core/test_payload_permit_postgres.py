"""Web staging, exact permit recovery and interrupted writes on PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.core.payload_ledger.test_permit import _FIRST, PermitCases, _stage

from elspeth.contracts.payload_admission import ClaimRequest, PayloadAdmissionError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import PayloadAttemptState, payload_attempts_table
from elspeth.core.payload_ledger.arbitration import PayloadContentionError
from elspeth.core.payload_ledger.attempts import abort_on, claim_on

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresPermit(PermitCases):
    """Run the same permit and lifecycle checks on a disposable schema."""

    def test_racing_retry_cannot_dispose_of_the_first_workers_claim(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        first = _stage(ledger_db, tmp_path, _FIRST)
        stage = first.admission
        with ThreadPoolExecutor(max_workers=1) as pool, ledger_db.write_connection() as conn:
            pending = claim_on(conn, stage.binding, stage.staging, attempt_id=uuid4().hex, members=(ClaimRequest(_FIRST.sha256, True),))
            with pytest.raises(PayloadContentionError):
                pool.submit(_stage, ledger_db, tmp_path, _FIRST).result(timeout=15)
        with pytest.raises(PayloadAdmissionError, match="pending"):
            _stage(ledger_db, tmp_path, _FIRST)
        with ledger_db.write_connection() as conn:
            assert conn.execute(select(payload_attempts_table.c.state)).scalar_one() == PayloadAttemptState.PENDING
            abort_on(conn, stage.binding, pending, disposition_id=uuid4().hex)
        assert _stage(ledger_db, tmp_path, _FIRST).admission == stage
