"""Since when a run waits for the audit database, for somebody who looks at the run."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from time import monotonic

from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts.database_url import parse_database_url
from elspeth.core.landscape.held_locks import seconds_waited_in_this_process
from elspeth.core.landscape.server_lock_waits import longest_wait_of_run

logger = logging.getLogger(__name__)

# All three are provisional until measured.
# A shorter wait is ordinary and says nothing to a user.
_SHOWN_AFTER = timedelta(seconds=5)
# How often the server is asked about one run, however many listeners it has.
_ASKED_EVERY_SECONDS = 2.0
# A payload step on PostgreSQL asks for its lock in pieces of 5 s, with a pause
# of at most a second in which nobody waits. So a wait goes on with the next one
# if it began a piece earlier, and is over when none was seen for this long.
_A_PIECE = timedelta(seconds=4.5)
_OVER_AFTER_SECONDS = 5.0


@dataclass(slots=True)
class _Seen:
    asked: float
    waiting: float = 0.0
    #: When the wait that was seen last began, and the first of its pieces.
    began: datetime | None = None
    since: datetime | None = None
    #: Whether it was long enough for a user when it was seen last.
    long: bool = False


class AuditWaits:
    """Answer for the runs of every server process on this audit database.

    PostgreSQL knows who waits, whichever process it belongs to. With SQLite
    this process works all runs and knows it itself. Nothing is stored, and a
    run that nobody looks at is not asked about. Not knowing is no wait.
    """

    def __init__(self, landscape_url: str) -> None:
        url = parse_database_url(landscape_url)
        self._engine: Engine | None = None
        if url.get_backend_name() == "postgresql":
            self._engine = create_engine(
                url,
                pool_size=1,
                max_overflow=0,
                pool_timeout=2,
                pool_pre_ping=True,
                hide_parameters=True,
                connect_args={"connect_timeout": 2},
            )
        self._seen: dict[str, _Seen] = {}
        self._guard = Lock()

    def since(self, run_id: str) -> datetime | None:
        """When the wait of the run began, or None."""
        now = monotonic()
        with self._guard:
            for other in [key for key, seen in self._seen.items() if now - seen.asked > 60.0]:
                del self._seen[other]
            seen = self._seen.get(run_id)
            ask = seen is None or now - seen.asked >= _ASKED_EVERY_SECONDS
            if seen is None:
                seen = self._seen[run_id] = _Seen(now)
            seen.asked = now if ask else seen.asked
        if ask:
            waited = self._seconds_waited(run_id)
            with self._guard:
                if waited is not None:
                    clock = datetime.now(UTC)
                    began = clock - timedelta(seconds=waited)
                    # Two readings of one beginning differ by some milliseconds.
                    if seen.began is None or began - seen.began > timedelta(seconds=1):
                        if seen.began is None or began - seen.began < _A_PIECE:
                            seen.since = began
                        seen.began = began
                    seen.waiting = now
                    seen.long = seen.since is not None and clock - seen.since >= _SHOWN_AFTER
                elif self._engine is None or now - seen.waiting >= _OVER_AFTER_SECONDS:
                    seen.since, seen.began, seen.long = None, None, False
        return seen.since if seen.long else None

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()

    def _seconds_waited(self, run_id: str) -> float | None:
        if self._engine is None:
            return seconds_waited_in_this_process(run_id)
        try:
            with self._engine.connect() as conn:
                return longest_wait_of_run(conn, run_id)
        except SQLAlchemyError as exc:
            logger.debug("The lock waits of a run could not be read: %s", type(exc).__name__)
            return None
