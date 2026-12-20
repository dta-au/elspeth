"""Interruption and progress reporting for the managed purge command."""

from __future__ import annotations

import signal
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event
from types import FrameType

import typer

from elspeth.core.payload_ledger.discovery import PurgeProjection
from elspeth.core.payload_ledger.executor import PurgePass


@contextmanager
def stop_after_disposition() -> Iterator[Event]:
    """Ask the executor to stop at a safe boundary, including on service shutdown."""
    stop = Event()

    def request_stop(signum: int, frame: FrameType | None) -> None:
        stop.set()

    previous = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, request_stop)
        yield stop
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def report_preview(preview: PurgeProjection) -> None:
    typer.echo(f"Dry run. {len(preview.retirements)} eligible associations in this snapshot.")
    typer.echo(
        f"Due run groups {len(preview.due_run)}, due share groups {len(preview.due_share)}, "
        f"unfinished groups {len(preview.recovery)}. More pages {'yes' if preview.has_more else 'no'}."
    )
    typer.echo("No changes made. Eligibility does not predict physical removals.")


def report_purge(root_id: str, result: PurgePass) -> None:
    """Report receipts separately from outstanding work and observed contention."""
    size = result.removed_bytes
    typer.echo(
        f"Root {root_id}. Physical removals {result.physical_removals}, "
        f"bytes {'unknown' if size is None else size}, already absent {result.absent}, "
        f"logical completions {result.logical_completions}."
    )
    for index, batch in enumerate(result.batches, start=1):
        fallback = batch.fallback.name if batch.fallback is not None else "none"
        typer.echo(
            f"Batch {index}. Retired {len(batch.retirements)}, advisory wait {batch.advisory_seconds:.3f}s, "
            f"fallback {fallback}, database deferrals {len(batch.deferred)}, occupied {len(batch.occupied)}, "
            f"pending groups observed {len(batch.pending)}, pending members observed {len(batch.pending_members)}, "
            f"quarantined {len(batch.quarantine_ids)}."
        )
        if batch.epoch is not None:
            typer.echo(
                f"Epoch {batch.epoch.epoch_id}, executor {batch.epoch.executor_id}, "
                f"close {batch.close.name}, receipt {batch.close_id or 'unavailable'}."
            )
        for audit_id in batch.quarantine_ids:
            typer.echo(f"Quarantine record {audit_id}. Check the audit before continuing.")
        for transfer in batch.unconfirmed_transfers:
            typer.echo(f"Transfer unconfirmed for issuance {transfer.issuance_id}. Check the audit before continuing.")
    for request in result.unresolved:
        epoch = request.reservation.epoch
        typer.echo(
            f"Unresolved issuance {request.issuance_id}, epoch {epoch.epoch_id}, executor {epoch.executor_id}. "
            "Recovery requires proof of executor exit and the request disposition."
        )
    if not result.complete:
        typer.echo(
            f"Partial progress. {len(result.pending_members)} observed members pending. "
            "Writers of affected payloads may be deferred. Resolve reported holds and invoke purge again.",
            err=True,
        )
