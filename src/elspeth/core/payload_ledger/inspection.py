"""Read-only diagnostic access to a run's registered payloads."""

from __future__ import annotations

from typing import TYPE_CHECKING, Never

from sqlalchemy import select

from elspeth.contracts.payload_identity import PayloadRunMode, _check_digest
from elspeth.contracts.payload_policy import RunPayloadPolicy
from elspeth.contracts.payload_store import IntegrityError, PayloadNotFoundError
from elspeth.core.landscape.schema import runs_table
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import files
from elspeth.core.payload_ledger.admission import load_admission_on
from elspeth.core.payload_ledger.binding import PayloadBindingError
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.uses import registered_on

if TYPE_CHECKING:
    from pathlib import Path

    from elspeth.core.landscape.database import LandscapeDB


def run_requires_payload_binding(db: LandscapeDB, run_id: str) -> bool:
    """Select recovery storage from the immutable admission."""
    r = runs_table.c
    with db.read_only_connection() as conn:
        mode = conn.scalar(select(r.payload_mode).where(r.run_id == run_id))
    if mode == PayloadRunMode.RUNNABLE:
        return True
    if mode in (PayloadRunMode.AUDIT_ONLY, PayloadRunMode.CANCELLED):
        return False
    raise PayloadBindingError("Recovery requires a run with a recorded payload admission")


class DiagnosticPayloadStore:
    """A read-only adapter for the PayloadStore expected by Landscape queries."""

    def __init__(self, db: LandscapeDB, root: Path, *, run_id: str, policy: RunPayloadPolicy | None = None) -> None:
        require_no_active_transaction(db.engine)
        self.db = db
        self.binding = require_ready_payload_root(db, root)
        self.run_id = run_id
        self._policy = (policy if policy is not None else RunPayloadPolicy()).reopen_policy

    def store(self, content: bytes) -> Never:
        """The Landscape query interface accepts a full PayloadStore."""
        raise PayloadBindingError("Diagnostic access cannot store payloads")

    def _read(self, key: str, max_bytes: int | None) -> bytes | None:
        require_no_active_transaction(self.db.engine)
        _check_digest(key)
        with self.db.read_only_connection() as conn:
            admission = load_admission_on(conn, self.binding, self.run_id)
            if admission.mode is not PayloadRunMode.RUNNABLE or key not in registered_on(
                conn, self.binding.namespace, (key,), run_id=self.run_id
            ):
                raise IntegrityError("Missing payload registration for this run")
        return files.read(self.binding, key, policy=self._policy, max_bytes=max_bytes)

    def retrieve(self, content_hash: str) -> bytes:
        data = self._read(content_hash, None)
        assert data is not None
        return data

    def retrieve_bounded(self, content_hash: str, *, max_bytes: int) -> bytes | None:
        return self._read(content_hash, max_bytes)

    def exists(self, content_hash: str) -> bool:
        try:
            self.retrieve_bounded(content_hash, max_bytes=0)
        except PayloadNotFoundError:
            return False
        return True
