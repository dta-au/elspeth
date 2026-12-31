"""Copy distinct inherited CONTENT in the child admission transaction."""

from sqlalchemy import Connection, literal, select

from elspeth.contracts.enums import RunStatus
from elspeth.contracts.payload_admission import PayloadAdmissionError
from elspeth.contracts.payload_identity import PayloadBinding, PayloadRunMode, _validate_id
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import payload_uses_table as uses
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root

_SOURCE_STATUSES = (RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_FAILURES, RunStatus.EMPTY)


def _source_on(conn: Connection, binding: PayloadBinding, run_id: str) -> None:
    from elspeth.core.payload_ledger.admission import load_admission_on

    r = runs.c
    mode = select(r.payload_mode).where(r.run_id == run_id, r.completed_at.is_not(None), r.status.in_(_SOURCE_STATUSES))
    if conn.scalar(mode) != PayloadRunMode.RUNNABLE:
        raise PayloadAdmissionError("Replay and verification require a completed source RUN with stored payloads")
    load_admission_on(conn, binding, run_id)


def inherit_on(conn: Connection, binding: PayloadBinding, run_id: str, parent: str, *, existing: bool) -> None:
    # New admissions check the parent before inserting the child header.
    if existing:
        _source_on(conn, binding, parent)
    u = uses.c
    content = select(u.digest).distinct().where(u.namespace == binding.namespace, u.owner_kind == "RUN", u.purpose == "CONTENT")
    source = content.where(u.owner_id == parent)
    copied = content.where(u.owner_id == run_id, u.site == "")
    missing = source.except_(copied)
    if existing:
        if conn.scalar(missing.limit(1)) is not None:
            raise PayloadAdmissionError("Incomplete inherited payload membership")
        return
    digests = missing.subquery()
    query = select(literal(binding.namespace), literal("RUN"), literal(run_id), literal("CONTENT"), literal(""), digests.c.digest).order_by(
        digests.c.digest
    )
    conn.execute(uses.insert().from_select(uses.c.keys(), query))


def check_source_payloads(db: LandscapeDB, *, binding: PayloadBinding, source_run_id: str) -> None:
    """Advisory CLI check only. A fresh locked decision is required before any use."""
    if not isinstance(db, LandscapeDB) or not isinstance(binding, PayloadBinding):
        raise PayloadAdmissionError("Expected a bound Landscape source")
    _validate_id(source_run_id, 64)
    if require_ready_payload_root(db, binding.root) != binding:
        raise PayloadAdmissionError("Source binding does not match the registered root")
    with db.read_only_connection() as conn:
        _source_on(conn, binding, source_run_id)


def check_ephemeral_source(db: LandscapeDB, *, source_run_id: str) -> None:
    """Only a completed audit-only source may hydrate an entirely in-memory run."""
    _validate_id(source_run_id, 64)
    r = runs.c
    header = select(r.run_id).where(
        r.run_id == source_run_id,
        r.payload_mode == PayloadRunMode.AUDIT_ONLY,
        r.payload_namespace.is_(None),
        r.payload_admission_hash.is_(None),
        r.completed_at.is_not(None),
        r.status.in_(_SOURCE_STATUSES),
    )
    with db.read_only_connection() as conn:
        if conn.scalar(header) is None:
            raise PayloadAdmissionError("Expected a completed audit-only source for in-memory replay or verification")
