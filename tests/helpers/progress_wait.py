"""Wait for a condition while the observed work keeps progressing.

A fixed deadline sized to an uncontended run fails a healthy run that is merely
slow on a loaded host, and still takes the whole deadline to report a real stall.
This wait fails as soon as the observed progress has stopped changing for
``stall_seconds``, and otherwise keeps waiting, up to an optional ceiling that
bounds work which progresses without ever finishing.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest


def wait_while_progressing[T](
    reached: Callable[[], T | None],
    progress: Callable[[], object],
    *,
    stall_seconds: float,
    describe: Callable[[], str],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = 0.25,
    ceiling_seconds: float | None = None,
) -> T:
    """Return ``reached()``'s first truthy value.

    ``progress()`` returns a snapshot of the work compared with ``!=``, for example
    per-state counts; any change counts as progress. The first snapshot is taken
    before the first ``reached()``. ``describe()`` is called only on failure, to say
    what state the work was left in. An exception from any callback propagates.

    Both limits are checked between polls, so a slow ``reached()`` or ``progress()``
    can overrun them, and a callback that blocks is never interrupted. A change seen
    after a long gap counts as progress even if the gap exceeded ``stall_seconds``.
    """
    start = clock()
    snapshot = progress()
    changed_at = start
    while True:
        value = reached()
        if value:
            return value
        now = clock()
        current = progress()
        if current != snapshot:
            snapshot, changed_at = current, now
        elif now - changed_at >= stall_seconds:
            pytest.fail(f"no progress for {stall_seconds} s (last change {now - changed_at:.1f} s ago); {describe()}")
        if ceiling_seconds is not None and now - start >= ceiling_seconds:
            pytest.fail(f"still progressing after {ceiling_seconds} s without reaching the condition; {describe()}")
        sleep(poll_seconds)
