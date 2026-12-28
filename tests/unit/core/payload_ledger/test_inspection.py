"""Inspection consumes only the exact run's currently published payload bytes."""

from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from elspeth.contracts.payload_store import IntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_refusals_table as refusals
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.arbitration import NestedAcquisitionError
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.inspection import DiagnosticPayloadStore
from elspeth.core.payload_ledger.provisioning import PayloadProvisioningError
from tests.fixtures.payload_files import sqlite_ledger as sqlite_ledger
from tests.fixtures.run_payload_admission import _admit


class InspectionCases:
    def test_read_uses_only_current_binding_and_exact_run_content(self, ledger_db: LandscapeDB, tmp_path: Path) -> None:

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

    @pytest.mark.parametrize("damage", ["absent", "unreadable", "corrupt"])
    def test_inspection_is_read_only(self, ledger_db: LandscapeDB, tmp_path: Path, damage: str) -> None:
        root = tmp_path / "owned"
        key = _admit(ledger_db, root, "first", b"published")
        reader = DiagnosticPayloadStore(ledger_db, root, run_id="first")
        path = root / key[:2] / key
        with ledger_db.read_only_connection() as conn:
            before = conn.execute(select(uses)).all()
        if damage == "absent":
            path.unlink()
            with pytest.raises(files.MissingPayloadError):
                reader.retrieve(key)
            assert not path.exists()
        elif damage == "unreadable":
            with patch.object(files, "_verify_bytes", side_effect=PermissionError("denied")), pytest.raises(files.PayloadUnavailableError):
                reader.retrieve(key)
            assert reader.retrieve(key) == b"published"
        else:
            path.write_bytes(b"damaged")
            with pytest.raises(IntegrityError, match="digest"):
                reader.retrieve(key)
            assert path.read_bytes() == b"damaged"
        with ledger_db.read_only_connection() as conn:
            assert conn.execute(select(uses)).all() == before
            assert conn.scalar(select(refusals.c.run_id)) is None


class TestSQLiteInspection(InspectionCases):
    """Read real registered files."""
