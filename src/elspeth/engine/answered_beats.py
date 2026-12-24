"""When a worker's own beats were answered, shared by its heartbeat and its sweep."""

from __future__ import annotations

from threading import Lock
from time import monotonic

__all__ = ["AnsweredBeats"]


class AnsweredBeats:
    """When this worker's beats for one run were last answered, on the monotonic clock.

    The run's lifecycle makes one record and hands it to every heartbeat thread
    that it starts for the run and to the leader's sweep for dead workers. The
    record belongs to neither of them, nor to a repository, because a run may
    build its repositories again while its heartbeat goes on.
    """

    def __init__(self) -> None:
        # Written by the heartbeat thread, read by the leader's sweep.
        self._guard = Lock()
        # No beat was due yet. The gaps count from here.
        self._last = monotonic()
        # The first answered beat after a gap longer than the window.
        self._resumed: float | None = None

    def note(self, *, window_seconds: float) -> None:
        """Record that a beat was answered now."""
        now = monotonic()
        with self._guard:
            if now - self._last > window_seconds:
                self._resumed = now
            self._last = now

    def silence_proves_death(self, *, window_seconds: float, grace_seconds: float) -> bool:
        """Whether a peer whose beats stopped may be taken for dead.

        One lock blocks everybody's beats: a long transaction of the leader,
        or on SQLite of any writer. So when the leader's own beats went
        unanswered for longer than their window, the peers' could not be
        answered either. They get one grace period from the leader's first
        answered beat, in which a peer that lives beats again.
        """
        now = monotonic()
        with self._guard:
            if now - self._last > window_seconds:
                return False
            return self._resumed is None or now - self._resumed > grace_seconds
