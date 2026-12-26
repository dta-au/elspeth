"""Hold a completed RUN's exact live publications through replay or verification.

A pin protects all inherited dependencies, including those needed only by the
source. It does not authorize any payload read. Consumers still check their
specific roles, and copying and admission each recheck the live pin.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from functools import partial

from sqlalchemy import Connection, func, or_, select

from elspeth.contracts.enums import RunMode, RunStatus
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import RunPayloadAdmission
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadBinding,
    PayloadHolderKind,
    PayloadPinError,
    PayloadRunMode,
    PinMember,
    UsePin,
    _validate_id,
)
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.database_clock import read_landscape_decision_time
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, PayloadHolderState, PayloadProvisioningState
from elspeth.core.landscape.schema import payload_associations_table as fields
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.landscape.schema import payload_obligations_table as obligations
from elspeth.core.landscape.schema import payload_pins_table as pins
from elspeth.core.landscape.schema import payload_publications_table as publications
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.admission import run_header_publication_keys
from elspeth.core.payload_ledger.arbitration import start_transaction
from elspeth.core.payload_ledger.authority import _utc, renew_staging_on
from elspeth.core.payload_ledger.durability import durable_transaction
from elspeth.core.payload_ledger.pins import (
    _lock_key,
    draft_source_pin,
    issue_drafted_pin_on,
    lock_source_and_target_on,
    matches_pin_on,
    matches_release_on,
    release_pin_on,
    require_source_pin_page_on,
    store_drafted_pin_on,
)
from elspeth.core.payload_ledger.provisioning import require_ready_payload_root
from elspeth.core.payload_ledger.publication import PublicationReceipt, _matching_claim, matches_publication_on

_PAGE = 100
# How long the source stays held without progress of the run that copies from it.
_SOURCE_PIN_PERIOD = timedelta(minutes=5)
_MODES = (RunMode.REPLAY, RunMode.VERIFY)
_SOURCE_STATUSES = (RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_FAILURES, RunStatus.EMPTY)


def source_pin_id(
    binding: PayloadBinding, *, holder: HolderKey, worker_id: str, request_id: str, reservation_id: str, mode: RunMode
) -> str:
    """Name a staging or committed target's source receipt. Grants no authority."""
    if (
        not isinstance(binding, PayloadBinding)
        or not isinstance(holder, HolderKey)
        or holder.kind is not PayloadHolderKind.RUN
        or not isinstance(mode, RunMode)
        or mode not in _MODES
    ):
        raise PayloadPinError("Expected a replay or verification RUN")
    _validate_id(worker_id, 128)
    _validate_id(request_id, 128)
    _validate_id(reservation_id, 32)
    # Key by reservation, not by requested source. A changed source must
    # conflict with the existing receipt, including on a lost response.
    return stable_hash(
        (
            "run-source",
            binding.store_id,
            binding.namespace,
            binding.root_id,
            holder.holder_id,
            str(holder.generation),
            worker_id,
            reservation_id,
            request_id,
            mode.value,
        )
    )


def _pin_id(admission: RunPayloadAdmission, mode: RunMode) -> str:
    stage = admission.staging
    return source_pin_id(
        admission.binding,
        holder=stage.holder,
        worker_id=stage.worker_id,
        request_id=admission.request_id,
        reservation_id=stage.reservation_id,
        mode=mode,
    )


def _matches_target_on(conn: Connection, admission: RunPayloadAdmission, *, staging: bool) -> bool:
    binding, stage = admission.binding, admission.staging
    h, n = holders.c, namespaces.c
    target = (
        select(h.generation)
        .join_from(holders, namespaces, h.namespace == n.namespace)
        .where(
            n.namespace == binding.namespace,
            n.store_id == binding.store_id,
            n.root_id == binding.root_id,
            n.state == PayloadProvisioningState.READY,
            n.schema_epoch == SQLITE_SCHEMA_EPOCH,
            h.kind == PayloadHolderKind.RUN,
            h.holder_id == stage.holder.holder_id,
            h.generation == stage.holder.generation,
            h.owner_id == stage.worker_id,
            h.reservation_id == stage.reservation_id,
            h.request_id == admission.request_id,
        )
    )
    if staging:
        target = target.where(
            h.state == PayloadHolderState.STAGING,
            ~select(runs.c.run_id).where(runs.c.run_id == stage.holder.holder_id).exists(),
        )
    return conn.scalar(target) is not None


def _source_on(conn: Connection, run_id: str, *, lock: bool) -> HolderKey:
    r = runs.c
    header = select(r.payload_generation).where(
        r.run_id == run_id,
        r.payload_holder_kind == PayloadHolderKind.RUN,
        r.payload_mode == PayloadRunMode.RUNNABLE,
        r.payloads_purged_at.is_(None),
        r.completed_at.is_not(None),
        r.status.in_(_SOURCE_STATUSES),
    )
    generation = conn.scalar(header.with_for_update() if lock else header)
    if generation is None:
        raise PayloadPinError("Expected a completed, unmarked source RUN with a ledger generation")
    return HolderKey(PayloadHolderKind.RUN, run_id, generation)


def _header_on(conn: Connection, binding: PayloadBinding, source: HolderKey) -> tuple[str, str]:
    """Check publication sizes and identify the source's own admission publication."""
    h, p, o = holders.c, publications.c, obligations.c
    reservation = conn.scalar(
        select(h.reservation_id).where(
            h.kind == source.kind,
            h.holder_id == source.holder_id,
            h.generation == source.generation,
            h.namespace == binding.namespace,
            h.state == PayloadHolderState.ACTIVE,
        )
    )
    if reservation is None:
        raise PayloadPinError("Expected the active source RUN generation")
    header_id, operation = run_header_publication_keys(reservation)
    owned = select(p.publication_id).where(
        p.namespace == binding.namespace,
        p.kind == source.kind,
        p.holder_id == source.holder_id,
        p.generation == source.generation,
    )
    header = owned.where(
        p.publication_id == header_id, p.operation_id == operation, p.owner_table == "runs", p.owner_key == source.holder_id
    )
    size = select(func.count()).select_from(obligations).where(o.publication_id == p.publication_id).scalar_subquery()
    if conn.scalar(header) is None or conn.scalar(owned.where(p.member_count != size).limit(1)) is not None:
        raise PayloadPinError("Incomplete source RUN publication")
    return header_id, operation


def _empty_on(conn: Connection, binding: PayloadBinding, source: HolderKey, header: tuple[str, str]) -> bool:
    header_id, operation = header
    empty = PublicationReceipt(header_id, binding.namespace, source, operation, "runs", source.holder_id, (), (), None)
    p = publications.c
    nonempty = select(p.publication_id).where(
        p.kind == source.kind,
        p.holder_id == source.holder_id,
        p.generation == source.generation,
        p.namespace == binding.namespace,
        p.member_count != 0,
    )
    return conn.scalar(nonempty.limit(1)) is None and matches_publication_on(conn, empty)


def _members_on(conn: Connection, binding: PayloadBinding, source: HolderKey) -> tuple[PinMember, ...]:
    """Select one exact claim witness per digest. Validate every contributing role."""
    o, f = obligations.c, fields.c
    live = (
        o.kind == source.kind,
        o.holder_id == source.holder_id,
        o.generation == source.generation,
        o.namespace == binding.namespace,
        o.retirement_id.is_(None),
    )
    roles = select(f.publication_id).where(
        f.publication_id == o.publication_id,
        f.sha256 == o.sha256,
        f.incarnation == o.incarnation,
        f.namespace == o.namespace,
        f.retirement_id.is_(None),
    )
    invalid = or_(~_matching_claim(), ~roles.exists(), o.critical != roles.where(f.critical.is_(True)).exists())
    if conn.scalar(select(o.publication_id).where(*live, invalid).limit(1)) is not None:
        raise PayloadPinError("Source publication lacks exact claim or role evidence")

    # A digest can occur in many operations. Group before limiting so one
    # high-fanout digest cannot span pages or hide a conflicting incarnation.
    statement = (
        select(o.sha256, func.min(o.incarnation), func.max(o.incarnation), func.min(o.attempt_id))
        .where(*live)
        .group_by(o.sha256)
        .order_by(o.sha256)
        .limit(_PAGE)
    )
    members: list[PinMember] = []
    while True:
        page = statement if not members else statement.where(o.sha256 > members[-1].sha256)
        rows = conn.execute(page).all()
        for digest, first, last, attempt in rows:
            if first != last:
                raise PayloadPinError("Conflicting live source incarnations")
            members.append(PinMember(digest, first, attempt))
        if len(rows) < _PAGE:
            return tuple(members)


def check_source_payloads(db: LandscapeDB, *, binding: PayloadBinding, source_run_id: str) -> None:
    """Advisory CLI check only. A fresh locked decision is required before any use."""
    if not isinstance(db, LandscapeDB) or not isinstance(binding, PayloadBinding):
        raise PayloadPinError("Expected a bound Landscape source")
    _validate_id(source_run_id, 64)
    if require_ready_payload_root(db, binding.root) != binding:
        raise PayloadPinError("Source binding does not match the registered root")
    with db.read_only_connection() as conn:
        source = _source_on(conn, source_run_id, lock=False)
        _header_on(conn, binding, source)


def check_ephemeral_source(db: LandscapeDB, *, source_run_id: str) -> None:
    """Only a completed audit-only source may hydrate an entirely in-memory run."""
    _validate_id(source_run_id, 64)
    r = runs.c
    header = select(r.run_id).where(
        r.run_id == source_run_id,
        r.payload_mode == PayloadRunMode.AUDIT_ONLY,
        r.payload_generation.is_(None),
        r.payload_admission_hash.is_(None),
        r.payloads_purged_at.is_(None),
        r.completed_at.is_not(None),
        r.status.in_(_SOURCE_STATUSES),
    )
    with db.read_only_connection() as conn:
        if conn.scalar(header) is None:
            raise PayloadPinError("Expected a completed, unmarked audit-only source for in-memory replay or verification")


def prepare_source_pin(db: LandscapeDB, *, admission: RunPayloadAdmission, source_run_id: str, mode: RunMode) -> UsePin | None:
    """Acquire or recover this staging request's exact pin before preflight.

    None requires a positive zero-member RUN publication and no other
    dependencies. A committed destination cannot acquire a new pin.
    """
    if (
        not isinstance(db, LandscapeDB)
        or not isinstance(admission, RunPayloadAdmission)
        or admission.mode is not PayloadRunMode.RUNNABLE
        or not isinstance(mode, RunMode)
        or mode not in _MODES
    ):
        raise PayloadPinError("Expected a staged replay or verification RUN")
    _validate_id(source_run_id, 64)
    binding, stage = admission.binding, admission.staging
    if stage.holder.holder_id == source_run_id:
        raise PayloadPinError("Expected distinct source and target RUNs")

    pin_id = _pin_id(admission, mode)
    # A completed RUN publishes nothing more. So its payloads are read and the
    # rows of the pin are built while nobody waits, and the writer only
    # requires that no purge or discrepancy has touched them since.
    with db.read_only_connection() as conn:
        source = _source_on(conn, source_run_id, lock=False)
        header = _header_on(conn, binding, source)
        members = _members_on(conn, binding, source)
        drafted_at = read_landscape_decision_time(conn)
    draft = None
    if members:
        draft = draft_source_pin(
            binding,
            source=source,
            members=members,
            pin_id=pin_id,
            owner_id=stage.reservation_id,
            drafted_at=drafted_at,
            duration=_SOURCE_PIN_PERIOD,
        )
    pin = None if draft is None else draft.pin

    def confirmed(conn: Connection) -> bool:
        if not _matches_target_on(conn, admission, staging=True):
            return False
        if pin is not None:
            return matches_pin_on(conn, pin)
        return (
            _source_on(conn, source_run_id, lock=False) == source
            and _header_on(conn, binding, source) == header
            and _empty_on(conn, binding, source, header)
        )

    with durable_transaction(db, transaction=partial(start_transaction, db), confirm=confirmed) as conn:
        if _source_on(conn, source_run_id, lock=True) != source:
            raise PayloadPinError("The source RUN changed while its pin was drafted")
        # Same order as lock_source_and_target_on, before a pin exists.
        for holder in sorted((source, stage.holder), key=lambda key: key.holder_id):
            _lock_key(conn, binding, holder)
        requests = [_pin_id(admission, m) for m in _MODES]
        previous = {
            row.pin_id: _utc(row.issued_at)
            for row in conn.execute(select(pins.c.pin_id, pins.c.issued_at).where(pins.c.pin_id.in_(requests)))
        }
        if pin is not None and pin_id in previous:
            # This request was committed before, perhaps while this writer waited for the source.
            pin = replace(pin, issued_at=previous[pin_id], expires_at=previous[pin_id] + _SOURCE_PIN_PERIOD)
        elif draft is not None and not previous:
            # Before the namespace is locked, which every payload writer needs.
            store_drafted_pin_on(conn, binding, draft)
        renew_staging_on(conn, binding, stage)
        if not _matches_target_on(conn, admission, staging=True):
            raise PayloadPinError("Expected the current uncommitted staging request")
        attached = admission.source_pin
        if previous.keys() - {pin_id} or (attached is not None and (attached != pin or not previous)):
            raise PayloadPinError("Conflicting source pin request")
        if draft is None or pin is None:
            if previous or not _empty_on(conn, binding, source, header):
                raise PayloadPinError("Missing affirmative empty source publication")
        elif previous:
            # The readback compares every member of the earlier pin with this draft.
            require_source_pin_page_on(conn, binding, pin, owner_id=stage.reservation_id, page=members[:1])
        else:
            issue_drafted_pin_on(conn, binding, draft)
    return pin


def release_source_pin(db: LandscapeDB, *, admission: RunPayloadAdmission, pin: UsePin) -> None:
    """Confirm exact release after target activation or abandonment, even after a mark."""
    if (
        not isinstance(db, LandscapeDB)
        or not isinstance(admission, RunPayloadAdmission)
        or admission.mode is not PayloadRunMode.RUNNABLE
        or not isinstance(pin, UsePin)
        or pin.owner_id != admission.staging.reservation_id
        or pin.pin_id not in {_pin_id(admission, mode) for mode in _MODES}
        or (admission.source_pin is not None and admission.source_pin != pin)
    ):
        raise PayloadPinError("Expected the exact source pin and its staging reservation")

    def confirmed(conn: Connection) -> bool:
        return _matches_target_on(conn, admission, staging=False) and matches_release_on(conn, pin)

    with durable_transaction(db, transaction=partial(start_transaction, db), confirm=confirmed) as conn:
        lock_source_and_target_on(conn, admission.binding, pin, target=admission.staging.holder)
        if not _matches_target_on(conn, admission, staging=False):
            raise PayloadPinError("Unknown target reservation")
        release_pin_on(conn, admission.binding, pin)
