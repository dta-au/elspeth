"""A fresh read cannot erase a recorded refusal."""

from pathlib import Path

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_dependencies import DependencyFailure, DependencyKind, DependencyRejection
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_refusals_table
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.rejections import record_refused_references
from elspeth.core.payload_ledger.runtime import RunPayloadStore
from tests.fixtures.payload_files import DATA, KEY, _file
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import active_run_payload
from tests.helpers.payload_writes import owner_uses


def refuse(ledger_db: LandscapeDB, tmp_path: Path) -> RunPayloadStore:
    store = active_run_payload(ledger_db, tmp_path / "payload", "refused")
    rejection = DependencyRejection("read", "blob_ref", DependencyKind.SCALAR, DependencyFailure.UNREGISTERED_PAYLOAD)
    record_refused_references(
        store._ledger,
        row_id="row",
        unreadable={KEY: (rejection,)},
        owner_table="token_work_items",
        owner_key="item",
        envelope_sha256="b" * 64,
    )
    return store


def test_borrow_after_confirmed_miss_requires_fresh_verification(ledger_db: LandscapeDB, tmp_path: Path) -> None:
    refused = refuse(ledger_db, tmp_path)
    with ledger_db.read_only_connection() as conn:
        decision = conn.execute(select(payload_refusals_table)).one()
    owner = active_run_payload(ledger_db, tmp_path / "payload", "owner")
    borrower = active_run_payload(ledger_db, tmp_path / "payload", "borrower")
    assert owner.store(DATA) == KEY
    path = _file(owner.binding, KEY)
    path.unlink()
    with pytest.raises(files.MissingPayloadError):
        owner.retrieve(KEY)
    with pytest.raises(files.MissingPayloadError):
        borrower.read_registered(KEY, declared=False)
    path.write_bytes(b"not the file")
    with pytest.raises(IntegrityError):
        borrower.read_registered(KEY, declared=False)
    assert not owner_uses(ledger_db, "RUN", "borrower")
    path.write_bytes(DATA)
    with pytest.raises(PayloadNotFoundError):
        refused.read_registered(KEY, declared=True, row_ids=("row",), step="read")
    assert borrower.read_registered(KEY, declared=False) == DATA
    assert owner_uses(ledger_db, "RUN", "borrower") == {(owner.binding.namespace, "RUN", "borrower", "CONTENT", "", KEY)}
    with ledger_db.read_only_connection() as conn:
        assert conn.execute(select(payload_refusals_table)).one() == decision
