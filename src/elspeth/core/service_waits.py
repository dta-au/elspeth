"""Only active model retries in this process, one entry per waiting query."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from threading import Event, Lock

from elspeth.contracts.generation import ModelWaitNotice
from elspeth.contracts.limiter_wait import limiter_cancellations

_guard = Lock()
_waiting: dict[ModelWait, ModelWaitNotice] = {}


class ModelWait:
    """Owned by one worker. A successful first try never takes the lock."""

    def __init__(self, run_id: str, stop: Event | None = None) -> None:
        self.run_id = run_id
        self._stop = stop
        self._signals: tuple[Event, ...] = ()
        self._since: datetime | None = None

    def retry(self, *, away: bool, remaining: float | None) -> None:
        now = datetime.now(UTC)
        if self._since is None:
            self._since = now
            self._signals = limiter_cancellations()
        if remaining is None:
            notice = ModelWaitNotice("startup", self._since, None)
        else:
            try:
                until = now + timedelta(seconds=remaining)
            except OverflowError:
                until = datetime.max.replace(tzinfo=UTC)
            notice = ModelWaitNotice("service_away" if away else "one_request", self._since, until.replace(microsecond=0))
        with _guard:
            _waiting[self] = notice

    def cancelled(self) -> bool:
        return (self._stop is not None and self._stop.is_set()) or any(signal.is_set() for signal in self._signals)

    def close(self) -> None:
        if self._since is not None:
            with _guard:
                del _waiting[self]
            self._since = None


def model_wait_of_run(run_id: str) -> ModelWaitNotice | None:
    """Keep the earliest waiting query's own reason and deadline together."""
    with _guard:
        active = (notice for wait, notice in _waiting.items() if wait.run_id == run_id and not wait.cancelled())
        return min(active, key=lambda notice: notice.since, default=None)
