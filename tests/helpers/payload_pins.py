"""Store pins and header rows in the order of the production writers, for tests that compose a transaction themselves."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

from sqlalchemy import Connection

from elspeth.contracts.payload_admission import RunPayloadAdmission
from elspeth.contracts.payload_identity import HolderKey, PayloadBinding, PinMember, UsePin
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.payload_ledger.pins import draft_source_pin, issue_drafted_pin_on, store_drafted_pin_on
from elspeth.core.payload_ledger.publication import StagedPublication, store_staged_rows_on


def issue_source_pin_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    source: HolderKey,
    members: tuple[PinMember, ...],
    pin_id: str,
    owner_id: str,
    duration: timedelta,
) -> UsePin:
    draft = draft_source_pin(
        binding,
        source=source,
        members=members,
        pin_id=pin_id,
        owner_id=owner_id,
        drafted_at=read_landscape_decision_time(conn),
        duration=duration,
    )
    # A test may catch a refusal and go on, where the production writer rolls everything back.
    with conn.begin_nested():
        store_drafted_pin_on(conn, binding, draft)
        issue_drafted_pin_on(conn, binding, draft)
    return draft.pin


@contextmanager
def header_rows_on(conn: Connection, admission: RunPayloadAdmission, publication: StagedPublication) -> Iterator[None]:
    """Store the rows of a RUN header before its admission begins."""
    store_staged_rows_on(conn, admission.binding, admission.staging, publication, source_pin=admission.source_pin)
    yield
