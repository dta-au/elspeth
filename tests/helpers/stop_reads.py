"""Tell a run's own looks at its stop signal from the look that each starting write takes.

A run can stop where the engine looks at the signal. A write transaction also
looks, once, when it starts: a write that starts after the stop keeps its
caller's own limit for a held lock. That look cuts nothing, so a test signal
that counts reads, or acts at one, leaves it out.
"""

from __future__ import annotations

import sys
from types import CodeType, FrameType

from elspeth.core.landscape.held_locks import RunLockWaits

_WRITE_LOOKS: CodeType = RunLockWaits.stopping.fget.__code__


def is_look_of_a_write(caller: FrameType | None) -> bool:
    """Whether ``caller``, the frame that called ``is_set``, belongs to the start or the wait of a write."""
    return caller is not None and caller.f_code is _WRITE_LOOKS


def asked_by_a_write() -> bool:
    """Call this directly in a test signal's ``is_set``."""
    return is_look_of_a_write(sys._getframe(2))
