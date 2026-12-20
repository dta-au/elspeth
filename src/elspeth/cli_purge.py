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
from elspeth.core.retention.report import purge_summary


@contextmanager
def stop_after_disposition() -> Iterator[Event]:
    """Ask the executor to stop at a safe boundary, including on service shutdown."""
    stop = Event()
    requested = False

    def request_stop(signum: int, frame: FrameType | None) -> None:
        # SIGTERM can interrupt SIGINT inside Event.set's non-reentrant lock.
        nonlocal requested
        if requested:
            return
        requested = True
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
    typer.echo(
        f"Expired staging {'yes' if preview.expired_staging else 'no'}, "
        f"invalidated attempts {'yes' if preview.invalidated_attempts else 'no'}."
    )
    typer.echo("No changes made. Eligibility does not predict physical removals.")


def report_purge(root_id: str, result: PurgePass) -> None:
    """Keep partial-progress warnings separate from the receipt summary."""
    lines, warning = purge_summary(root_id, result)
    for line in lines:
        typer.echo(line)
    if warning is not None:
        typer.echo(warning, err=True)
