"""File checks always use the current bytes without altering prior evidence."""

from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_refusals_table
from elspeth.core.payload_ledger import files
from tests.fixtures.payload_files import DATA, KEY, LOCAL, SHARED, _file
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.payload_writes import owner_uses


class DiscrepancyCases:
    @pytest.mark.parametrize("shared", [False, True])
    def test_absent_reappearing_and_corrupt(self, ledger_db: LandscapeDB, tmp_path: Path, shared: bool) -> None:
        policy = RunPayloadPolicy(reopen_policy=SHARED if shared else LOCAL)
        store = active_run_payload(ledger_db, tmp_path / "payload", "owner", policy=policy)
        assert store.store(DATA) == KEY
        path = _file(store.binding, KEY)
        expected = {(store.binding.namespace, "RUN", "owner", "CONTENT", "", KEY)}
        for _ in range(2):
            path.unlink()
            with pytest.raises(files.PayloadUnavailableError if shared else files.MissingPayloadError) as caught:
                store.retrieve(KEY)
            if shared:
                assert isinstance(caught.value, files.PayloadUnavailableError) and caught.value.unseen_digest == KEY
            path.write_bytes(b"bad")
            for action in (lambda: store.retrieve(KEY), lambda: store.store(DATA), lambda: store.verify((KEY,))):
                with pytest.raises(IntegrityError):
                    action()
                assert path.read_bytes() == b"bad"
            assert owner_uses(ledger_db, "RUN", "owner") == expected
            with ledger_db.read_only_connection() as conn:
                assert conn.execute(select(payload_refusals_table)).all() == []
            path.unlink()
            assert store.store(DATA) == KEY
            assert store.retrieve(KEY) == DATA


class TestSQLiteDiscrepancy(DiscrepancyCases):
    pass
