"""Large exact use readback leaves the next PostgreSQL query on an ordinary cursor."""

from hashlib import sha256
from pathlib import Path

import pytest
from psycopg import ServerCursor
from sqlalchemy import event, select
from tests.fixtures import payload_postgres
from tests.fixtures.landscape import record_statement_binds
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.fixtures.run_payload_admission import completed_source
from tests.helpers.payload_writes import owner_uses
from tests.unit.core.payload_ledger.test_retirement import RetainedUseCases

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table
from elspeth.core.payload_ledger.uses import PayloadUse, recorded_on

ledger_db = payload_postgres.ledger_db
pytestmark = pytest.mark.testcontainer


class TestPostgresRetainedUses(RetainedUseCases):
    def test_large_reference_readback_resets_cursor_mode(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        completed_source(ledger_db, tmp_path, payloads=1001)
        actual = owner_uses(ledger_db, "RUN", "origin")
        (namespace,) = {use[0] for use in actual}
        wanted = {
            PayloadUse(namespace, "RUN", "origin", "CONTENT", "", sha256(f"source payload {i}".encode()).hexdigest()) for i in range(1001)
        }
        assert actual == wanted
        observed = []
        with ledger_db.read_only_connection() as conn:

            @event.listens_for(conn, "after_cursor_execute")
            def observe(connection, cursor, statement, parameters, context, many):
                observed.append((isinstance(cursor, ServerCursor), cursor.rowcount))

            with record_statement_binds() as binds:
                assert recorded_on(conn, wanted) == wanted
            assert binds.max_binds <= 999 and len(observed) > 1
            assert sum(n for _, n in observed) == 1001 and all(0 < n <= 150 for _, n in observed)
            assert conn.scalar(select(payload_uses_table.c.owner_id).limit(1)) == "origin"
            assert observed[-1] == (False, 1)
