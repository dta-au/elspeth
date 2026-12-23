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
from elspeth.core.payload_ledger.leftovers import LeftoverProgress, LeftoverTotals
from elspeth.core.retention.report import leftover_summary, purge_summary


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
        # A lost terminal ends the command as an interrupt does: at a safe boundary.
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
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
        f"invalidated attempts {'yes' if preview.invalidated_attempts else 'no'}, "
        f"expired source pins {preview.expired_source_pins}."
    )
    typer.echo("No changes made. Eligibility does not predict physical removals.")


def report_purge(root_id: str, result: PurgePass) -> None:
    """Keep partial-progress warnings separate from the receipt summary."""
    lines, warning = purge_summary(root_id, result)
    for line in lines:
        typer.echo(line)
    if warning is not None:
        typer.echo(warning, err=True)


_LINE_LIMIT = 100


class LeftoverReport:
    """Print digests and counts as each page is decided. Never file content, never more than a bounded list."""

    def __init__(self, root_id: str) -> None:
        self._root_id = root_id
        self._omitted = 0
        self._printed = 0

    def _line(self, text: str) -> None:
        if self._printed < _LINE_LIMIT:
            typer.echo(text)
            self._printed += 1
        else:
            self._omitted += 1

    def step(self, step: LeftoverProgress) -> None:
        for key in step.leftovers:
            self._line(f"Leftover file {key}")
        for temp in step.temps:
            self._line(f"Leftover temporary file {temp.sha256} {temp.temp_id}")
        for key in step.young:
            self._line(f"Too recent, left {key}")
        for temp in step.young_temps:
            self._line(f"Too recent, left temporary file {temp.sha256} {temp.temp_id}")
        for key in step.unplaced:
            self._line(f"No run on record at its time, left {key}")
        for temp in step.unplaced_temps:
            self._line(f"No run on record at its time, left temporary file {temp.sha256} {temp.temp_id}")
        for key in step.held:
            self._line(f"Left for a live run {key}")
        for temp in step.held_temps:
            self._line(f"Left for a live run, temporary file {temp.sha256} {temp.temp_id}")
        for name in step.unknown:
            # A name on disk is untrusted text. Print it escaped and bounded.
            shown = ascii(name.name if name.shard is None else f"{name.shard}/{name.name}")
            self._line(f"Not recognised, left {shown[:160]}")
        for key in step.removed:
            self._line(f"Removed file {key}")
        for temp in step.removed_temps:
            self._line(f"Removed temporary file {temp.sha256} {temp.temp_id}")

    def finish(self, totals: LeftoverTotals, *, delete: bool = False) -> None:
        if self._omitted:
            typer.echo(f"{self._omitted} further lines not shown. The counts below include them.")
        lines, warning = leftover_summary(self._root_id, totals, delete=delete)
        for line in lines:
            typer.echo(line)
        if warning is not None:
            typer.echo(warning, err=True)
