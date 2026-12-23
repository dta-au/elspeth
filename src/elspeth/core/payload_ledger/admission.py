"""Bind a RUN at header creation on the run repository's write connection.

The repository still inserts the header, permit and leadership seat. Use a
dedicated write transaction: leader deadline issuance cannot use a savepoint.
The outer owner alone commits. A failed header composition aborts that whole
transaction even if the repository catches the exception.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import Connection, event, select
from sqlalchemy.engine import RootTransaction

from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.enums import RunStatus
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.payload_admission import AuditOnlyAdmission, PayloadAdmissionError, RunPayloadAdmission, SealedAttempt
from elspeth.contracts.payload_identity import (
    HolderKey,
    PayloadAuthority,
    PayloadBinding,
    PayloadHolderKind,
    PayloadRunMode,
)
from elspeth.contracts.run_start import RunStartPermitBinding
from elspeth.core.landscape.database import WRITE_INTENT_OPTION
from elspeth.core.landscape.lease_deadlines import rollback_failed_commit
from elspeth.core.landscape.run_start_admission import RunStartAdmissionState
from elspeth.core.landscape.schema import SQLITE_SCHEMA_EPOCH, PayloadAttemptState, PayloadHolderState, PayloadProvisioningState
from elspeth.core.landscape.schema import payload_acquisitions_table as acquisitions
from elspeth.core.landscape.schema import payload_attempts_table as attempts
from elspeth.core.landscape.schema import payload_holders_table as holders
from elspeth.core.landscape.schema import payload_namespaces_table as namespaces
from elspeth.core.landscape.schema import run_coordination_table as seats
from elspeth.core.landscape.schema import run_start_admissions_table as permits
from elspeth.core.landscape.schema import run_workers_table as workers
from elspeth.core.landscape.schema import runs_table as runs
from elspeth.core.payload_ledger.attempts import count_publishable_on, require_seals_on
from elspeth.core.payload_ledger.authority import (
    PREPARATION_RELEASED,
    lock_run_admission_on,
    renew_staging_on,
    require_authority_on,
    retire_staging_on,
)
from elspeth.core.payload_ledger.binding import recheck_payload_binding

_SCOPE = "elspeth_run_payload_admission"


def run_header_publication_keys(reservation_id: str) -> tuple[str, str]:
    """Return the publication and operation IDs of this reservation's RUN header."""
    return stable_hash(("run-header", reservation_id)), f"run-header:{reservation_id}"


def _selected(seals: tuple[SealedAttempt, ...], admitted: tuple[SealedAttempt, ...]) -> bool:
    known = {seal.attempt_id: seal for seal in admitted}
    return all(seal.attempt_id in known and known[seal.attempt_id] == seal for seal in seals)


@dataclass(frozen=True, slots=True)
class RunAdmissionResult:
    """Values for the original INSERT. An existing header grants no leader token."""

    mode: PayloadRunMode
    generation: int | None
    admission_hash: str | None
    existing: bool

    def require_staging_on(
        self, conn: Connection, binding: PayloadBinding, authority: PayloadAuthority, seals: tuple[SealedAttempt, ...]
    ) -> None:
        """Restrict pre-promotion publication to this open admission and its exact selection."""
        if not conn.in_transaction() or conn.invalidated or _SCOPE not in conn.info:
            raise PayloadAdmissionError("No current RUN admission")
        scope = conn.info[_SCOPE]
        if (
            not isinstance(scope, _Creation)
            or scope.result is not self
            or scope.connection is not conn
            or scope.transaction is not conn.get_transaction()
            or self.mode is not PayloadRunMode.RUNNABLE
            or not isinstance(scope.admission, RunPayloadAdmission)
            or scope.admission.binding != binding
            or scope.admission.staging != authority
            or type(seals) is not tuple
            or any(not isinstance(seal, SealedAttempt) for seal in seals)
            or not _selected(seals, scope.admission.sealed)
        ):
            raise PayloadAdmissionError("Publication requires the exact creating RUN transaction and seals")
        _check_header(conn, authority.holder.holder_id, self, scope.permit, scope.admission)
        require_authority_on(conn, binding, authority)


@dataclass(frozen=True, slots=True)
class _Creation:
    result: RunAdmissionResult
    connection: Connection
    transaction: RootTransaction
    admission: RunPayloadAdmission | AuditOnlyAdmission
    permit: RunStartPermitBinding | None


def _writer(conn: Connection) -> RootTransaction:
    tx = conn.get_transaction()
    options = conn.get_execution_options()
    if tx is None or not tx.is_active or conn.invalidated or WRITE_INTENT_OPTION not in options or options[WRITE_INTENT_OPTION] is not True:
        raise PayloadAdmissionError("RUN admission requires the caller's write transaction")
    return tx


def _permit_state(conn: Connection, run_id: str, permit: RunStartPermitBinding | None) -> RunStartAdmissionState | None:
    row = conn.execute(select(permits).where(permits.c.run_id == run_id)).one_or_none()
    if row is None and permit is None:
        return None
    if row is None or permit != RunStartPermitBinding(row.run_id, row.permit_id, row.permit_epoch, row.subject_hash):
        raise PayloadAdmissionError("The RUN start permit does not match")
    return RunStartAdmissionState(row.state)


def _check_header(
    conn: Connection,
    run_id: str,
    result: RunAdmissionResult,
    permit: RunStartPermitBinding | None,
    admission: RunPayloadAdmission | AuditOnlyAdmission,
) -> None:
    run, seat = runs.c, seats.c
    row = conn.execute(
        select(
            run.payload_mode,
            run.payload_generation,
            run.payload_admission_hash,
            run.replay_from_run_id,
            run.status,
            run.completed_at,
            run.payloads_purged_at,
            seat.leader_worker_id,
            seat.leader_epoch,
        )
        .join(seats, seat.run_id == run.run_id)
        .where(run.run_id == run_id)
    ).one_or_none()
    if (
        row is None
        or row.leader_epoch < 1
        or (not result.existing and row.leader_epoch != 1)
        or (row.payload_mode, row.payload_generation, row.payload_admission_hash)
        != (
            result.mode,
            result.generation,
            result.admission_hash,
        )
    ):
        raise PayloadAdmissionError("Missing or mismatched RUN payload header or seat")
    if (
        row.replay_from_run_id is not None
        and isinstance(admission, RunPayloadAdmission)
        and admission.source_pin is not None
        and row.replay_from_run_id != admission.source_pin.holder.holder_id
    ):
        raise PayloadAdmissionError("Replay source does not match the pinned RUN")
    state = _permit_state(conn, run_id, permit)
    cancelled = result.mode is PayloadRunMode.CANCELLED
    if permit is not None and (not result.existing or cancelled) and state is not RunStartAdmissionState.PREPARED:
        raise PayloadAdmissionError("New admission requires a PREPARED permit")
    if cancelled:
        active_workers = conn.scalar(select(workers.c.worker_id).where(workers.c.run_id == run_id, workers.c.status == "active").limit(1))
        if (
            row.status != RunStatus.INTERRUPTED
            or row.completed_at is None
            or row.leader_worker_id is not None
            or active_workers is not None
        ):
            raise PayloadAdmissionError("Cancellation must create a closed, vacant RUN")
    elif not result.existing:
        if row.status != RunStatus.RUNNING or row.completed_at is not None or row.payloads_purged_at is not None:
            raise PayloadAdmissionError("New run header must be open and unmarked")
        active = conn.scalar(
            select(workers.c.worker_id).where(
                workers.c.run_id == run_id,
                workers.c.worker_id == row.leader_worker_id,
                workers.c.status == "active",
                workers.c.role == "leader",
            )
        )
        if active is None:
            raise PayloadAdmissionError("New RUN requires its first leader and active membership")


@dataclass(frozen=True, slots=True)
class DigestRange:
    """How many sealed members a selection has up to one digest, from the range before it."""

    last: str
    members: int


@dataclass(frozen=True, slots=True)
class CheckedManifest:
    """A staged selection that was compared with its records before the writer of the header opened."""

    admission: RunPayloadAdmission
    permit: RunStartPermitBinding | None
    fingerprint: str
    ranges: tuple[DigestRange, ...]


def require_same_attempts_on(conn: Connection, admission: RunPayloadAdmission) -> None:
    """Every surviving staging attempt must be sealed and selected, and every selected one must survive."""
    keys = {s.attempt_id for s in admission.sealed}
    a, holder = attempts.c, admission.staging.holder
    live = select(a.attempt_id, a.state).where(
        a.kind == PayloadHolderKind.RUN,
        a.holder_id == holder.holder_id,
        a.generation == holder.generation,
        a.state.in_((PayloadAttemptState.PENDING, PayloadAttemptState.SEALED)),
    )
    with conn.execute(live).yield_per(100) as rows:
        for row in rows:
            if row.state != PayloadAttemptState.SEALED or row.attempt_id not in keys:
                raise PayloadAdmissionError("Incomplete staged RUN manifest")
            keys.remove(row.attempt_id)
    if keys:
        raise PayloadAdmissionError("Missing staged RUN attempt")


def require_exact_borrowing_on(conn: Connection, admission: RunPayloadAdmission) -> None:
    """A member that the run did not supply itself must come from its source pin, and the pin from nowhere else."""
    pin = admission.source_pin
    if not admission.sealed and pin is None:
        return
    a, acquired, holder = attempts.c, acquisitions.c, admission.staging.holder
    borrowed = (
        select(acquired.sha256, acquired.incarnation)
        .join(attempts, a.attempt_id == acquired.attempt_id)
        .where(
            a.kind == PayloadHolderKind.RUN,
            a.holder_id == holder.holder_id,
            a.generation == holder.generation,
            a.state == PayloadAttemptState.SEALED,
            acquired.supplied.is_(False),
        )
    )
    expected = set() if pin is None else {(member.sha256, member.incarnation) for member in pin.members}
    with conn.execute(borrowed).yield_per(100) as rows:
        if {(row.sha256, row.incarnation) for row in rows} != expected:
            raise PayloadAdmissionError("Borrowed RUN members require their exact current source pin")


def renew_preparation_on(conn: Connection, admission: RunPayloadAdmission) -> None:
    """Require the reservation and the source pin of a staged RUN, and start their time again."""
    from elspeth.core.payload_ledger.pins import lock_source_and_target_on, require_source_pin_page_on

    stage, pin = admission.staging, admission.source_pin
    if pin is not None:
        lock_source_and_target_on(conn, admission.binding, pin, target=stage.holder)
    renew_staging_on(conn, admission.binding, stage)
    if pin is not None:
        # The recorded manifest hash covers the other members.
        require_source_pin_page_on(conn, admission.binding, pin, owner_id=stage.reservation_id, page=pin.members[:1])


def _require_unchanged(conn: Connection, checked: CheckedManifest) -> None:
    """Lock what was checked before this writer opened, and require that nobody has changed it since.

    The records of a sealed attempt do not change. So the writer does not
    compare them again while others wait for it. It checks the attempts and
    everything that a purge or a found discrepancy can change.
    """
    admission = checked.admission
    renew_preparation_on(conn, admission)
    require_same_attempts_on(conn, admission)
    after = None
    for expected in checked.ranges:
        if count_publishable_on(conn, admission.binding, admission.staging.holder, after=after, last=expected.last) != expected.members:
            # The complete check names the reason.
            _check_manifest(conn, admission)
            raise PayloadAdmissionError("The staged RUN changed during its admission")
        after = expected.last


def _check_manifest(conn: Connection, admission: RunPayloadAdmission) -> None:
    """Every surviving staging attempt must be sealed and independently covered.

    A large manifest takes long, and each page of it is progress, so the
    reservation and the source pin are renewed with each.
    """
    stage = admission.staging
    renew_staging_on(conn, admission.binding, stage)
    pin = admission.source_pin
    if pin is not None:
        from elspeth.core.payload_ledger.pins import require_source_pin_on, require_source_pin_page_on

        require_source_pin_on(conn, admission.binding, pin, owner_id=stage.reservation_id)
    require_same_attempts_on(conn, admission)
    for page in batched(admission.sealed, 100, strict=False):
        require_seals_on(conn, admission.binding, stage, page)
        renew_staging_on(conn, admission.binding, stage)
        if pin is not None:
            require_source_pin_page_on(conn, admission.binding, pin, owner_id=stage.reservation_id, page=pin.members[:1])
    require_exact_borrowing_on(conn, admission)


def _promote(conn: Connection, admission: RunPayloadAdmission) -> None:
    # The check at the start of this admission holds the locks of both
    # holders and of every digest until the caller commits, so no other
    # writer can have changed them. This writer must not have added work.
    require_same_attempts_on(conn, admission)
    stage = admission.staging
    h = holders.c
    changed = conn.execute(
        holders.update()
        .where(
            h.kind == PayloadHolderKind.RUN,
            h.holder_id == stage.holder.holder_id,
            h.generation == stage.holder.generation,
            h.namespace == admission.binding.namespace,
            h.reservation_id == stage.reservation_id,
            h.request_id == admission.request_id,
            h.owner_id == stage.worker_id,
            h.expire_unadmitted.is_(stage.expire_unadmitted),
            h.state == PayloadHolderState.STAGING,
        )
        .values(state=PayloadHolderState.ACTIVE, expires_at=None)
    )
    if changed.rowcount != 1:
        raise PayloadAdmissionError("Staged RUN changed before promotion")


def _reject_early_commit(conn: Connection) -> None:
    rollback_failed_commit(conn)
    raise PayloadAdmissionError("Cannot commit an incomplete RUN admission")


@contextmanager
def admit_run_on(
    conn: Connection,
    *,
    run_id: str,
    admission: RunPayloadAdmission | AuditOnlyAdmission,
    permit: RunStartPermitBinding | None,
    checked: CheckedManifest | None = None,
) -> Iterator[RunAdmissionResult]:
    """Create on a dedicated outer writer, or observe the exact prior decision.

    ``checked`` is the comparison of this admission with its records from
    before the writer opened. Without it the writer compares all of them.
    """
    tx = _writer(conn)
    if conn.in_nested_transaction() or _SCOPE in conn.info:
        raise PayloadAdmissionError("RUN admission requires a dedicated outer transaction")
    if type(run_id) is not str or not 1 <= len(run_id) <= 64:
        raise PayloadAdmissionError("Invalid run identity")
    if permit is not None and (type(permit) is not RunStartPermitBinding or permit.run_id != run_id):
        raise PayloadAdmissionError("Permit belongs to another RUN")
    if checked is not None and (type(checked) is not CheckedManifest or checked.admission is not admission or checked.permit != permit):
        raise PayloadAdmissionError("The checked manifest belongs to another admission")

    if isinstance(admission, RunPayloadAdmission):
        stage = admission.staging
        if (
            stage.holder.holder_id != run_id
            or stage.staging_permit != permit
            or (admission.mode is PayloadRunMode.CANCELLED and permit is None)
        ):
            raise PayloadAdmissionError("Expected the exact RUN and cancellation permit")
        if admission.source_pin is not None:
            from elspeth.core.payload_ledger.pins import lock_source_and_target_on

            lock_source_and_target_on(conn, admission.binding, admission.source_pin, target=stage.holder)
        h = holders.c
        row = conn.execute(
            select(holders)
            .where(h.kind == PayloadHolderKind.RUN, h.holder_id == run_id, h.generation == stage.holder.generation)
            .with_for_update()
        ).one_or_none()
        if (
            row is None
            or row.namespace != admission.binding.namespace
            or row.request_id != admission.request_id
            or row.reservation_id != stage.reservation_id
            or row.owner_id != stage.worker_id
            or row.expire_unadmitted is not stage.expire_unadmitted
        ):
            raise PayloadAdmissionError("Staging request does not match the reserved RUN")
        recheck_payload_binding(conn, admission.binding)
        existing = conn.scalar(select(runs.c.run_id).where(runs.c.run_id == run_id)) is not None
        result = RunAdmissionResult(
            admission.mode, stage.holder.generation, admission.fingerprint(permit) if checked is None else checked.fingerprint, existing
        )
        if not existing:
            if row.state != PayloadHolderState.STAGING:
                released = row.state == PayloadHolderState.RETIRED and stage.expire_unadmitted
                raise PayloadAdmissionError(PREPARATION_RELEASED if released else "Expected a current staging reservation")
            if checked is not None:
                _require_unchanged(conn, checked)
            elif admission.mode is PayloadRunMode.RUNNABLE:
                _check_manifest(conn, admission)
        elif admission.mode is PayloadRunMode.CANCELLED:
            if row.state != PayloadHolderState.RETIRED or row.retirement_id != admission.cancellation_id:
                raise PayloadAdmissionError("Cancellation disposition does not match")
        elif row.state != PayloadHolderState.ACTIVE:
            raise PayloadAdmissionError("Missing promoted RUN generation")
    elif isinstance(admission, AuditOnlyAdmission) and permit is None:
        lock_run_admission_on(conn, run_id)
        if (
            conn.scalar(
                select(holders.c.generation)
                .where(holders.c.kind == PayloadHolderKind.RUN, holders.c.holder_id == run_id)
                .limit(1)
                .with_for_update()
            )
            is not None
        ):
            raise PayloadAdmissionError("Cannot replace a reserved RUN with an audit-only header")
        existing = conn.scalar(select(runs.c.run_id).where(runs.c.run_id == run_id)) is not None
        result = RunAdmissionResult(PayloadRunMode.AUDIT_ONLY, None, None, existing)
    else:
        raise PayloadAdmissionError("Expected a typed RUN admission")

    if result.existing:
        _check_header(conn, run_id, result, permit, admission)
        yield result
        return

    info = conn.info
    event.listen(conn, "commit", _reject_early_commit)
    info[_SCOPE] = _Creation(result, conn, tx, admission, permit)
    try:
        yield result
        if _writer(conn) is not tx or conn.in_nested_transaction():
            raise PayloadAdmissionError("RUN admission lost its creating transaction")
        _check_header(conn, run_id, result, permit, admission)
        if isinstance(admission, RunPayloadAdmission):
            if admission.cancellation_id is not None:
                retire_staging_on(
                    conn, admission.binding, admission.staging, retirement_id=admission.cancellation_id, cancellation_permit=permit
                )
            else:
                _promote(conn, admission)
    except BaseException:
        if tx.is_active:
            tx.rollback()
        raise
    finally:
        del info[_SCOPE]
        event.remove(conn, "commit", _reject_early_commit)


def matches_admission_on(
    conn: Connection,
    *,
    run_id: str,
    admission: RunPayloadAdmission | AuditOnlyAdmission,
    permit: RunStartPermitBinding | None,
) -> bool:
    """Read back the exact committed admission. This neither grants nor renews authority."""
    if permit is not None and (type(permit) is not RunStartPermitBinding or permit.run_id != run_id):
        return False
    if isinstance(admission, RunPayloadAdmission):
        stage = admission.staging
        binding = admission.binding
        h, n = holders.c, namespaces.c
        cancelled = admission.mode is PayloadRunMode.CANCELLED
        if stage.holder.holder_id != run_id or stage.staging_permit != permit or (cancelled and permit is None):
            return False
        generation = conn.scalar(
            select(h.generation)
            .join_from(holders, namespaces, h.namespace == n.namespace)
            .where(
                n.store_id == binding.store_id,
                n.root_id == binding.root_id,
                n.namespace == binding.namespace,
                n.state == PayloadProvisioningState.READY,
                n.schema_epoch == SQLITE_SCHEMA_EPOCH,
                h.kind == PayloadHolderKind.RUN,
                h.holder_id == run_id,
                h.generation == stage.holder.generation,
                h.owner_id == stage.worker_id,
                h.request_id == admission.request_id,
                h.reservation_id == stage.reservation_id,
                h.expire_unadmitted.is_(stage.expire_unadmitted),
                h.state == (PayloadHolderState.RETIRED if cancelled else PayloadHolderState.ACTIVE),
                h.retirement_id == admission.cancellation_id,
            )
        )
        if generation is None:
            return False
        expected = RunAdmissionResult(admission.mode, generation, admission.fingerprint(permit), True)
    elif isinstance(admission, AuditOnlyAdmission) and permit is None:
        expected = RunAdmissionResult(PayloadRunMode.AUDIT_ONLY, None, None, True)
    else:
        return False
    try:
        _check_header(conn, run_id, expected, permit, admission)
    except PayloadAdmissionError:
        return False
    return True


def resolve_run_authority_on(
    conn: Connection,
    binding: PayloadBinding,
    *,
    token: CoordinationToken,
    prepared_permit: RunStartPermitBinding | None = None,
) -> PayloadAuthority:
    """Rebind an independently fenced leader to the existing promoted generation."""
    _writer(conn)
    if type(token) is not CoordinationToken or (prepared_permit is not None and type(prepared_permit) is not RunStartPermitBinding):
        raise PayloadAdmissionError("Expected an exact RUN leader and permit")
    r, h = runs.c, holders.c
    # Read only immutable identity here. require_authority_on locks the
    # leader, membership and current RUN before checking the holder.
    row = conn.execute(
        select(r.payload_generation, h.reservation_id)
        .join(holders, (h.kind == r.payload_holder_kind) & (h.holder_id == r.run_id) & (h.generation == r.payload_generation))
        .where(r.run_id == token.run_id, r.payload_mode == PayloadRunMode.RUNNABLE)
    ).one_or_none()
    if row is None:
        raise PayloadAdmissionError("Expected a live, bound RUN")
    key = HolderKey(PayloadHolderKind.RUN, token.run_id, row.payload_generation)
    authority = PayloadAuthority(key, token.worker_id, token.leader_epoch, reservation_id=row.reservation_id, token=token)
    require_authority_on(conn, binding, authority)
    if prepared_permit is not None:
        if _permit_state(conn, token.run_id, prepared_permit) is not RunStartAdmissionState.PREPARED:
            raise PayloadAdmissionError("Expected a PREPARED RUN permit")
    elif conn.scalar(select(permits.c.state).where(permits.c.run_id == token.run_id)) == RunStartAdmissionState.PREPARED:
        raise PayloadAdmissionError("Prepared restart requires its exact permit")
    return authority
