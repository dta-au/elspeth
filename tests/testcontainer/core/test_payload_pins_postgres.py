"""PostgreSQL serializes use and acceptance with grant close."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select
from tests.fixtures import payload_postgres as postgres
from tests.fixtures.payload_grants import _COPY, _DIGEST, make_share
from tests.helpers.payload_clock import _wait_until_blocked
from tests.unit.core.payload_ledger.test_pins import MembershipCases

from elspeth.contracts.payload_identity import PayloadGrantError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import payload_grants_table as grants
from elspeth.core.landscape.schema import payload_imports_table
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger import grants as module

ledger_db, postgres_url = postgres.ledger_db, postgres.postgres_url
pytestmark = pytest.mark.testcontainer


class TestMembershipPostgres(MembershipCases):
    """Apply the same exact evidence requirements to PostgreSQL."""


@pytest.mark.parametrize("operation", ["read", "remint", "import"])
@pytest.mark.parametrize("change", ["close", "expire"])
def test_concurrent_use_rechecks_authority(
    ledger_db: LandscapeDB, tmp_path: Path, operation: str, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, grant = make_share(ledger_db, tmp_path)
    end = grant.expires_at - timedelta(minutes=1)
    with service.hold(grant, expires_at=end) as held:

        def admit_reader() -> None:
            if operation == "read":
                held.retrieve(_DIGEST)
            elif operation == "remint":
                service.remint(grant_id=grant.grant_id, snapshot_sha256=_DIGEST, expires_at=grant.expires_at, bearer_expires_at=end)
            else:
                held.accept_import(import_id=held.import_id, destination_id="private", manifest_hash=_COPY)

        with (
            patch.object(files, "read", side_effect=AssertionError("read without live authority")),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            with ledger_db.write_connection() as writer:
                assert writer.scalar(select(grants.c.grant_id).with_for_update()) == grant.grant_id
                reader = pool.submit(admit_reader)
                _wait_until_blocked(ledger_db)
                assert not reader.done()
                if change == "close":
                    writer.execute(
                        grants.update().where(grants.c.grant_id == grant.grant_id).values(closed_at=read_landscape_decision_time(writer))
                    )
                else:
                    monkeypatch.setattr(module, "read_landscape_decision_time", lambda conn: end)
            with pytest.raises(PayloadGrantError):
                reader.result()
    with ledger_db.read_only_connection() as check:
        assert check.scalar(select(payload_imports_table.c.import_id)) is None
