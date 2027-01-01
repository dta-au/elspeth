"""How long a query is tried again while the model service gives no answer.

Two kinds of failure look alike for one request but not for a run. A service
that says it is busy or away, or that cannot be reached, costs every row that
asks it, so the row waits for it by the step's whole limit. Any other server
error, or an answer that does not arrive in time, can belong to this one
request. Such a row must not hold the worker for an hour, and still outlasts a
short outage that shows itself in this way.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final

from elspeth.contracts.call_mode import CallModeSession
from elspeth.contracts.enums import CallType
from elspeth.contracts.generation import LLMClientError, MalformedGenerationError
from elspeth.contracts.limiter_wait import exclude_limiter_waits, limiter_cancellations, waiting_for_service
from elspeth.core.service_waits import ModelWait
from elspeth.plugins.infrastructure.row_time_limit import RowTimeLimit

# Provisional until measured. An outage of an hour costs about 125 requests.
_FIRST_PAUSE_SECONDS: Final = 1.0
_LONGEST_PAUSE_SECONDS: Final = 30.0
# For a failure that can belong to the one request.
_REQUEST_LIMIT_SECONDS: Final = 600.0
_REQUEST_LEAST_TRIES: Final = 3
# How soon a wait notices a stop, or that the engine no longer waits for the row.
_NOTICE_SECONDS: Final = 0.05


class ServiceWait:
    """The time of one row for requests that got no answer. Its queries share it.

    ``budget`` is the step's limit in seconds. Time in the local rate limiter
    does not count. In replay and verify the record decides where the row ends.
    """

    def __init__(
        self,
        *,
        budget: float,
        session: CallModeSession | None,
        state_id: str,
        shutdown_event: threading.Event | None,
        notice: ModelWait | None,
        reasons: tuple[str, ...] = (),
    ) -> None:
        self._budget = budget
        self._shutdown_event = shutdown_event
        self._notice = notice
        self._started = time.monotonic()
        self.limit = RowTimeLimit(
            self.elapsed,
            session=session,
            state_id=state_id,
            # Each query has one such call, whether or not its provider records what it sent too.
            call_type=CallType.LLM,
            added_later=frozenset({"rejected_attempts"}),
            reasons=reasons,
        )
        self.next_query()

    def next_query(self) -> None:
        """Begin the tries of another query. The time of the row goes on."""
        self.tries = 0
        self._pause = _FIRST_PAUSE_SECONDS
        self._service_away = False
        self._query_began = self.elapsed()
        self._allowed = self._budget

    def elapsed(self) -> float:
        return time.monotonic() - self._started

    @contextmanager
    def request(self) -> Iterator[None]:
        """Leave the limiter waits of a request out of the row's time."""
        with exclude_limiter_waits() as waits:
            try:
                yield
            except MalformedGenerationError:
                if self._notice is not None:
                    self._notice.close()
                raise
            else:
                if self._notice is not None:
                    self._notice.close()
            finally:
                self._started += waits.waited_seconds()

    def budget_spent(self) -> bool:
        """Whether the whole limit of the step ends the row here."""
        return self.limit.reached(self._budget)

    def is_over(self, failure: LLMClientError) -> bool:
        """Whether the row ends with this failure, which got no answer to judge."""
        self.tries += 1
        self._service_away = self._service_away or failure.service_away or failure.refusal is not None
        self._allowed = self._budget
        if not self._service_away and self.tries >= _REQUEST_LEAST_TRIES:
            self._allowed = min(self._budget, self._query_began + _REQUEST_LIMIT_SECONDS)
        if self.limit.reached(self._allowed):
            return True
        if self._notice is not None:
            self._notice.retry(away=self._service_away, remaining=self._allowed - self.limit.now, refusal=failure.refusal)
        return False

    def stopped_in_pause(self) -> bool:
        """Pause before the next try. True at once if the run stops or the engine no longer waits for this row.

        The last pause ends with the limit, so the row's last try comes after
        its whole time.
        """
        seconds = self.limit.pause(self._pause, self._allowed)
        self._pause = min(self._pause * 2, _LONGEST_PAUSE_SECONDS)
        signals = limiter_cancellations()
        if self._shutdown_event is not None:
            signals = (self._shutdown_event, *signals)
        if any(signal.is_set() for signal in signals):
            return True
        if seconds <= 0:
            return False
        with waiting_for_service():
            if not signals:
                time.sleep(seconds)
                return False
            ends = time.monotonic() + seconds
            while (left := ends - time.monotonic()) > 0:
                signals[0].wait(min(left, _NOTICE_SECONDS))
                if any(signal.is_set() for signal in signals):
                    return True
        return False

    def allowed_seconds(self) -> float:
        """The limit that ended the row, on the clock of ``elapsed``."""
        return self.limit.allowed(self._allowed)
