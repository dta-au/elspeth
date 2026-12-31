"""Identical installations converge without transferring Web supply rights."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pytest

from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.payload_files import DATA, KEY, _file
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import WEB_POLICY, active_run_payload
from tests.helpers.payload_writes import _another_process, owner_uses


class DedupCases:
    @pytest.mark.parametrize("existing", [True, False])
    def test_competing_installs(self, ledger_db: LandscapeDB, tmp_path: Path, existing: bool) -> None:
        root = tmp_path / "payload"
        first = active_run_payload(ledger_db, root, "first", policy=WEB_POLICY)
        other = replace(WEB_POLICY, read_user_id="other")
        path = _file(first.binding, KEY)
        if existing:
            assert first.store(DATA) == KEY
        with _another_process(ledger_db) as db:
            second = active_run_payload(db, root, "second", policy=other)
            with pytest.raises(PayloadNotFoundError):
                second.read_registered(KEY, declared=False)
            gate = Barrier(2)

            def write(store: RunPayloadStore) -> str:
                gate.wait(60)
                return store.store(DATA)

            with ThreadPoolExecutor(2) as pool:
                assert list(pool.map(write, (first, second))) == [KEY, KEY]
            for store in (first, second):
                assert owner_uses(db, "RUN", store.run_id) == {
                    (first.binding.namespace, "RUN", store.run_id, p, "", KEY) for p in ("SUPPLIED", "CONTENT")
                }
                token = store.authority.token
                assert token is not None
                assert RunPayloadStore.resume(db, binding=store.binding, token=token, policy=store.policy).retrieve(KEY) == DATA
        assert path.read_bytes() == DATA
        assert path.stat().st_nlink == 1
        assert not list(path.parent.glob(".*.tmp"))
        borrower = active_run_payload(ledger_db, root, "borrower", policy=other)
        assert borrower.read_registered(KEY, declared=False) == DATA
        assert owner_uses(ledger_db, "RUN", "borrower") == {(first.binding.namespace, "RUN", "borrower", "CONTENT", "", KEY)}
        foreign = active_run_payload(ledger_db, root, "foreign", policy=replace(other, read_auth_provider_type="oidc"))
        with patch.object(files, "read") as read, pytest.raises(PayloadNotFoundError):
            foreign.read_registered(KEY, declared=False)
        read.assert_not_called()
        path.write_bytes(b"conflict")
        with pytest.raises(IntegrityError):
            borrower.store(DATA)
        assert path.read_bytes() == b"conflict"


class TestSQLiteDedup(DedupCases):
    pass
