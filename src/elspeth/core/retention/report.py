"""Bounded operator summaries of acknowledged purge receipts and outstanding work."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime

from elspeth.core.landscape.schema import PayloadPermitState
from elspeth.core.payload_ledger.executor import CloseState, PurgePass, PurgeProgress
from elspeth.core.payload_ledger.issuance import PurgeMember
from elspeth.core.payload_ledger.leftovers import LeftoverTotals

_DETAIL_LIMIT = 10


def _audit_id(value: str) -> str:
    """Only display bounded, terminal-safe identifiers."""
    return value if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else "[withheld]"


def _details[T](lines: list[str], items: tuple[T, ...], label: str) -> Iterator[T]:
    yield from items[:_DETAIL_LIMIT]
    if len(items) > _DETAIL_LIMIT:
        lines.append(f"{len(items) - _DETAIL_LIMIT} additional {label} omitted. Check the audit for details.")


def _member(member: PurgeMember) -> str:
    return f"group {_audit_id(member.work_id)}, SHA256 prefix {member.sha256[:16]}, incarnation {member.incarnation}"


def _report_batch_details(lines: list[str], batch: PurgeProgress) -> None:
    if batch.epoch is not None:
        label = "receipt" if batch.closed else "unconfirmed close ID"
        lines.append(
            f"Epoch {_audit_id(batch.epoch.epoch_id)}, executor {_audit_id(batch.epoch.executor_id)}, "
            f"close {batch.close.name}, {label} {_audit_id(batch.close_id) if batch.close_id else 'unavailable'}."
        )
    for plan in _details(lines, batch.pending, "groups"):
        lines.append(f"Pending group {_audit_id(plan.work_id)}, state {plan.state.name} at batch end.")
    for item in _details(lines, batch.deferred, "deferrals"):
        lines.append(f"Deferred retirement {item.holder.kind.name}, SHA256 prefix {item.sha256[:16]}, incarnation {item.incarnation}.")
    failures = tuple(item for item in batch.dispositions if item.state in (PayloadPermitState.FAILED, PayloadPermitState.UNSENT))
    for outcome in _details(lines, failures, "failed or unsent dispositions"):
        request = outcome.issuance
        lines.append(
            f"Disposition {_audit_id(outcome.disposition_id)} {outcome.state.name}, issuance {_audit_id(request.issuance_id)}, "
            f"{_member(request.reservation.member)}."
        )
    for audit_id in _details(lines, batch.quarantine_ids, "quarantine records"):
        lines.append(f"Quarantine record {_audit_id(audit_id)}. Check the audit before continuing.")
    for transfer in _details(lines, batch.unconfirmed_transfers, "unconfirmed transfers"):
        lines.append(f"Transfer unconfirmed for issuance {_audit_id(transfer.issuance_id)}. Check the audit before continuing.")
    for prior in _details(lines, batch.superseded, "superseded issuances"):
        lines.append(f"Superseded issuance {_audit_id(prior.issuance_id)}. Check the audit for the current disposition.")


def purge_summary(root_id: str, result: PurgePass) -> tuple[tuple[str, ...], str | None]:
    """Report receipts separately from outstanding work and observed contention."""
    size = result.removed_bytes
    lines = [
        f"Root {_audit_id(root_id)}. Physical removals {result.physical_removals}, "
        f"bytes {'unknown' if size is None else size}, already absent {result.absent}, "
        f"logical completions {result.logical_completions}."
    ]
    for index, batch in enumerate(result.batches, start=1):
        fallback = batch.fallback.name if batch.fallback is not None else "none"
        lines.append(
            f"Batch {index}. Retired {len(batch.retirements)}, advisory wait {batch.advisory_seconds:.3f}s, "
            f"fallback {fallback}, database deferrals {len(batch.deferred)}, occupied {len(batch.occupied)}, "
            f"pending groups observed {len(batch.pending)}, pending members observed {len(batch.pending_members)}, "
            f"quarantined {len(batch.quarantine_ids)}, database contention {'yes' if batch.contention else 'no'}, "
            f"more work {'yes' if batch.more else 'no'}, stop or deadline {'yes' if batch.stopped else 'no'}."
        )
        _report_batch_details(lines, batch)
        lines.append(
            f"Expired stages {batch.expired_stages}, reaped attempts {batch.reaped_attempts}, expired source pins {batch.expired_source_pins}."
        )
    members = result.pending_members
    for member in _details(lines, members, "pending members"):
        lines.append(f"Pending member {_member(member)}.")
    unresolved = result.unresolved
    for request in _details(lines, unresolved, "unresolved issuances"):
        epoch = request.reservation.epoch
        lines.append(
            f"Unresolved issuance {_audit_id(request.issuance_id)}, epoch {_audit_id(epoch.epoch_id)}, "
            f"executor {_audit_id(epoch.executor_id)}, {_member(request.reservation.member)}. "
            "Recovery requires proof of executor exit and the request disposition."
        )
    warning = None
    if not result.complete:
        if unresolved:
            action = "Recovery is blocked. Waiting or retrying cannot establish executor exit or request disposition."
        elif any(batch.close not in (CloseState.CLOSED, CloseState.NO_EPOCH) or batch.unconfirmed_transfers for batch in result.batches):
            action = "Check the exact epoch and transfer records in the audit before continuing."
        else:
            action = "Resolve reported holds and invoke purge again."
        warning = f"Partial progress. {len(members)} observed members pending. Writers of affected payloads may be deferred. {action}"
    return tuple(lines), warning


LEFTOVER_CURRENT_OPTION = "--database-is-current"


def _later_files(totals: LeftoverTotals) -> str | None:
    """The sign of a database older than the folder, with its count and newest time."""
    if not totals.later or totals.later_newest is None:
        return None
    return (
        f"{totals.later} unrecorded files are newer than every run recorded in this database; the newest changed at "
        f"{_file_time(totals.later_newest)}. That is what a payload folder looks like to an older copy of its database, "
        "for example one restored from a backup."
    )


def leftover_summary(root_id: str, totals: LeftoverTotals, *, delete: bool = False) -> tuple[tuple[str, ...], str | None]:
    """Counts only. A removal names the audit operation that recorded its temporary files.

    ``delete`` says that a removal was asked for, also when it ended in the counting pass.
    """
    lines = [
        f"Root {_audit_id(root_id)}. Entries listed {totals.listed}, with a ledger record {totals.registered}, "
        f"gone during the scan {totals.vanished}.",
        f"Leftover files {totals.leftovers}, too recent {totals.young}. "
        f"Leftover temporary files {totals.temps}, too recent {totals.young_temps}, with a ledger record {totals.attributed_temps}. "
        f"Names not recognised {totals.unknown}.",
        f"Left because a run that is still live started before them: files {totals.held}, temporary files {totals.held_temps}."
        + ("" if totals.held_since is None else f" The oldest live run or holder started at {_file_time(totals.held_since.timestamp())}."),
        f"Left because no run recorded in this database was active at their time: files {totals.unplaced}, "
        f"temporary files {totals.unplaced_temps}.",
    ]
    unexplained = (
        f"{totals.unexplained} files were written when no run recorded in this database was active, so this command never "
        "removes them. Check that the database and the payload folder come from the same backup moment."
        if totals.unexplained
        else None
    )
    later = _later_files(totals)
    if later is not None:
        lines.append(later)
    if totals.refused:
        later = (
            f"Nothing was removed, because {totals.later} unrecorded files are newer than every run recorded in this database. "
            f"Files that a newer copy of this database has recorded would be lost. If this is the newest copy, repeat with "
            f"{LEFTOVER_CURRENT_OPTION}."
        )
    else:
        later = None
    if not totals.removing:
        if not delete:
            lines.append("Report only. No changes made. Repeat with --delete to remove the leftover files.")
        elif not totals.refused:
            lines.append("Nothing was removed: the count of the folder did not finish.")
        warning = None if totals.complete else "The scan stopped before the end of the folder. Counts are partial."
        return tuple(lines), " ".join(text for text in (warning, later, unexplained) if text is not None) or None
    lines.append(
        f"Removed files {totals.removed}, bytes {totals.removed_bytes}, already absent {totals.already_absent}. "
        f"Removed temporary files {totals.removed_temps}, kept {totals.retained_temps}, failed {totals.failed_temps}, "
        f"already absent {totals.absent_temps}."
    )
    lines.append(
        f"Kept because a run recorded them {totals.now_referenced}, held by other cleanup {totals.occupied}, "
        f"failed {totals.failed}, unresolved {totals.unresolved}, quarantined {totals.quarantined}, pending {totals.pending}."
    )
    lines.append(f"Audit operation for temporary files {_audit_id(totals.operation_id)}.")
    warning = None
    if not totals.complete:
        if totals.unresolved:
            action = (
                "A removal was requested and its result is not recorded, so that file may or may not be there. "
                "It is not decided again and its bytes cannot be stored until this is resolved. "
                "Do not remove it by hand. Follow the runbook guidance for an unresolved issuance."
                + (f" Files: {', '.join(totals.begun)}." if totals.begun else "")
            )
        elif totals.quarantined:
            action = "Check the quarantine records in the audit before continuing."
        elif totals.begun:
            action = (
                f"The removal of {len(totals.begun)} files was begun and is not finished: {', '.join(totals.begun)}. "
                "Until this command has run again, a pipeline run that stores the same content waits and then stops with an "
                "error. Run the command again now. Afterwards resume such a run if it had finished reading its source; "
                "otherwise start it again."
            )
        else:
            action = "Run the command again to continue."
        warning = later if totals.refused else f"Partial progress. {action}"
    return tuple(lines), " ".join(text for text in (warning, unexplained) if text is not None) or None


def _file_time(when: float) -> str:
    return datetime.fromtimestamp(when, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def leftover_removal_line(database: str, folder: str, found: LeftoverTotals) -> str:
    """What a confirmed removal would take, from a full read-only pass. Counts, sizes and times only."""
    count = found.leftovers + found.temps
    text = f"Database {database}, payload folder {folder}: {count} files in no ledger record can be removed"
    if found.oldest is None or found.newest is None:
        text += "."
    else:
        text += f", {found.leftover_bytes} bytes, changed between {_file_time(found.oldest)} and {_file_time(found.newest)}."
    later = _later_files(found)
    return (
        f"{text} {found.unexplained} further files that no recorded run explains are left. "
        + ("" if later is None else later + " ")
        + "Continue only if this is the newest copy of this database: files that a newer copy has recorded would be lost."
    )
