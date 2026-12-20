"""Inspection consumes only the exact run's currently published payload bytes."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import update

from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import runs_table
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.liveness import NestedAcquisitionError
from elspeth.core.payload_ledger.provisioning import PayloadProvisioningError
from elspeth.core.payload_ledger.runtime import RunPayloadContext
from tests.unit.core.payload_ledger.test_runtime import promoted


def _admit(db: LandscapeDB, root: Path, run_id: str, data: bytes) -> str:
    context = RunPayloadContext.stage(db, root=root, run_id=run_id)
    key = context.store.store_as(data, field_name="test", critical=True)
    promoted(context)
    return key


def _mark(db: LandscapeDB) -> None:
    with db.write_connection() as conn:
        marked = conn.execute(update(runs_table).where(runs_table.c.run_id == "first").values(payloads_purged_at=datetime.now(UTC)))
        assert marked.rowcount == 1


class InspectionCases:
    def test_read_uses_only_current_generation_and_exact_published_claim(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore

        root = tmp_path / "owned"
        key = _admit(ledger_db, root, "first", b"published")
        other = _admit(ledger_db, root, "second", b"other")
        reader = DiagnosticPayloadStore(ledger_db, root, run_id="first")
        assert reader.exists(key)
        assert reader.retrieve(key) == b"published"
        assert reader.retrieve_bounded(key, max_bytes=9) == b"published"
        assert reader.retrieve_bounded(key, max_bytes=8) is None
        with pytest.raises(IntegrityError):
            reader.retrieve(other)
        with pytest.raises(PayloadBindingError):
            reader.store(b"never")
        with ledger_db.read_only_connection(), pytest.raises(NestedAcquisitionError):
            reader.retrieve(key)
        with pytest.raises(PayloadProvisioningError):
            DiagnosticPayloadStore(ledger_db, tmp_path / "wrong", run_id="first")
        assert not (tmp_path / "wrong").exists()

    @pytest.mark.parametrize("fail_on_read", [False, True])
    def test_mark_during_read_is_observed_even_if_query_returns_bytes(
        self, ledger_db: LandscapeDB, tmp_path: Path, fail_on_read: bool
    ) -> None:
        from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore

        root = tmp_path / "owned"
        key = _admit(ledger_db, root, "first", b"shared")
        assert _admit(ledger_db, root, "second", b"shared") == key
        reader = DiagnosticPayloadStore(ledger_db, root, run_id="first")
        read = files.read_held

        def mark_and_return(*args, **kwargs):
            _mark(ledger_db)
            if fail_on_read:
                raise IntegrityError("bytes unavailable")
            return read(*args, **kwargs)

        with patch.object(files, "read_held", side_effect=mark_and_return) as lookup:
            with pytest.raises(PayloadNotFoundError):
                reader.retrieve(key)
            assert not reader.exists(key)
            lookup.assert_called_once()
        assert DiagnosticPayloadStore(ledger_db, root, run_id="second").retrieve(key) == b"shared"

    def test_unexplained_absence_is_not_classified_as_purge(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:
        from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore

        root = tmp_path / "owned"
        key = _admit(ledger_db, root, "first", b"published")
        reader = DiagnosticPayloadStore(ledger_db, root, run_id="first")
        (root / key[:2] / key).unlink()
        with pytest.raises(IntegrityError):
            reader.retrieve(key)
        assert not (root / key[:2] / key).exists()


class TestSQLiteInspection(InspectionCases):
    @pytest.fixture
    def ledger_db(self, tmp_path: Path) -> Iterator[LandscapeDB]:
        with LandscapeDB.from_url(f"sqlite:///{tmp_path / 'inspect.db'}") as db:
            yield db
