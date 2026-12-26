"""Compare a staged RUN with its records before the writer of its header opens.

The header, its payloads and the first seat are one transaction. While that
runs, no other process can write to a SQLite database. Its length would
follow the number of payloads that the run takes over. So everything that
does not change any more is read, compared and built here, in pages, and the
writer only checks what another process can have changed since.
"""

from __future__ import annotations

from collections import Counter
from functools import partial
from itertools import batched

from sqlalchemy import Connection, select

from elspeth.contracts.payload_admission import AuditOnlyAdmission, RunPayloadAdmission
from elspeth.contracts.payload_identity import PayloadHolderKind, PayloadRunMode
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import PayloadHolderState
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.transaction_ownership import require_no_active_transaction
from elspeth.core.payload_ledger import bulk_rows
from elspeth.core.payload_ledger.admission import (
    CheckedManifest,
    renew_preparation_on,
    require_exact_borrowing_on,
    require_same_attempts_on,
)
from elspeth.core.payload_ledger.arbitration import start_transaction
from elspeth.core.payload_ledger.attempts import require_recorded_seals_on
from elspeth.core.payload_ledger.durability import durable_transaction

_PAGE = 100
# After this many pages the reservation and the source pin are renewed.
_PAGES_PER_RENEWAL = 100


def check_admission(
    db: LandscapeDB, admission: RunPayloadAdmission | AuditOnlyAdmission, *, permit: RunStartPermitBinding | None
) -> CheckedManifest | None:
    """Check a runnable admission in pages. There is nothing to check for any other, nor for one that has been decided."""
    require_no_active_transaction(db.engine)
    if not isinstance(admission, RunPayloadAdmission) or admission.mode is not PayloadRunMode.RUNNABLE:
        return None
    h, stage = holders.c, admission.staging

    def staged(conn: Connection) -> bool:
        state = conn.scalar(
            select(h.state).where(
                h.kind == PayloadHolderKind.RUN, h.holder_id == stage.holder.holder_id, h.generation == stage.holder.generation
            )
        )
        return bool(state == PayloadHolderState.STAGING)

    with db.read_only_connection() as conn:
        if not staged(conn):
            return None
        require_same_attempts_on(conn, admission)
        require_exact_borrowing_on(conn, admission)
    pages = tuple(batched(admission.sealed, _PAGE, strict=False))
    for number, page in enumerate(pages):
        with db.read_only_connection() as conn:
            require_recorded_seals_on(conn, admission.binding, stage, page)
        if number % _PAGES_PER_RENEWAL == _PAGES_PER_RENEWAL - 1:
            # A renewal without an answer is settled by the RUN that is still staged: the next one moves the ends again.
            with durable_transaction(db, transaction=partial(start_transaction, db), confirm=staged) as conn:
                renew_preparation_on(conn, admission)
    # Two attempts of one run can hold the same payload.
    counts = Counter(member.sha256 for sealed in admission.sealed for member in sealed.members)
    ranges = tuple(
        bulk_rows.DigestRange(digests[-1], sum(counts[digest] for digest in digests))
        for digests in batched(sorted(counts), bulk_rows.ROWS_PER_STATEMENT, strict=False)
    )
    return CheckedManifest(admission, permit, admission.fingerprint(permit), ranges)
