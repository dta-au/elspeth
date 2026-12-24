"""One rule for a row which a time or capacity limit ends.

A live run measures the time. In replay and verify no clock decides: their own
speed says nothing about the source run. The row ends where the source row made
no further call, if a limit is its recorded reason.
"""

from collections import deque
from collections.abc import Callable

from pydantic import JsonValue

from elspeth.contracts.audit import NodeStateFailed
from elspeth.contracts.call_mode import CallModeSession
from elspeth.contracts.enums import CallType, RunMode
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError, PluginRetryableError, VerifiedDocumentRetryableError
from elspeth.contracts.recorded_error import read_node_error
from elspeth.contracts.results import TransformResult
from elspeth.core.landscape.data_flow.serialization import record_transform_reason

_LIMIT_REASONS = ("retry_timeout", "poll_timeout")
# Textract gives the error of a checked document the identity of that check.
_RETRIED_ERRORS = (PluginRetryableError.__name__, VerifiedDocumentRetryableError.__name__)


class RowTimeLimit:
    """The time limits of one attempt at a row, in seconds since ``elapsed`` began.

    ``elapsed`` is the plugin's own clock. ``call_type`` is the type of the call
    which each request of the plugin records. ``added_later`` names the fields
    which the plugin adds to its reason after the limit has ended the row.
    """

    def __init__(
        self,
        elapsed: Callable[[], float],
        *,
        session: CallModeSession | None,
        state_id: str | None,
        call_type: CallType,
        added_later: frozenset[str] = frozenset(),
    ) -> None:
        if session is not None and state_id is None:
            raise FrameworkBugError("Replay and verify need the state of the row")
        self.elapsed = elapsed
        self.now = 0.0
        self._session = session
        self._state_id = state_id or ""
        self._call_type = call_type
        self._added_later = added_later
        self._recorded: dict[str, JsonValue] | None = None
        self._open_calls: deque[str] | None = None

    def reached(self, seconds: float) -> bool:
        """Whether the limit ends the row here."""
        if self._session is None:
            self.now = self.elapsed()
            return self.now >= seconds
        recorded = self._source_failure(self._session)
        return "reason" in recorded and recorded["reason"] in _LIMIT_REASONS and self._source_ended(self._session)

    def retryable(self, seconds: float) -> bool:
        """Whether the limit ends this attempt here with an error for the engine to retry."""
        if self._session is None:
            return self.reached(seconds)
        recorded = self._source_failure(self._session)
        return "type" in recorded and recorded["type"] in _RETRIED_ERRORS and self._source_ended(self._session)

    def exceeded_by(self, wait: float, seconds: float) -> bool:
        """Whether a requested wait is longer than the time left. The record has already answered this."""
        return self._session is None and wait > seconds - self.now

    def pause(self, wait: float, seconds: float) -> float:
        """How long to wait before the next call. Replay sends nothing and does not wait."""
        if self._session is None:
            return min(wait, seconds - self.now)
        return min(wait, seconds) if self._session.mode is RunMode.VERIFY and not self.reached(seconds) else 0.0

    def spent(self) -> float:
        """The seconds after which the limit ended the row."""
        if self._session is None:
            return self.now
        recorded = self._source_failure(self._session)
        elapsed = recorded["elapsed_seconds"] if "elapsed_seconds" in recorded else None
        if type(elapsed) is int or type(elapsed) is float:
            return elapsed
        raise AuditIntegrityError("The recorded time limit has no valid elapsed time")

    def confirm(self, result: TransformResult) -> TransformResult:
        """The result of the ended row. In replay and verify its reason must be the recorded one."""
        if self._session is None:
            return result
        if result.reason is None:
            raise FrameworkBugError("A time limit ends a row with an error")
        recorded = self._source_failure(self._session)
        if self._comparable(read_node_error(record_transform_reason(result.reason).text)) != self._comparable(recorded):
            # A call which differs now can end the row at another place.
            if not (self._session.mode is RunMode.VERIFY and self._session.row_has_mismatch(current_state_id=self._state_id)):
                raise AuditIntegrityError("The recorded time limit does not agree with the recorded calls")
            self._session.record_row_mismatch(current_state_id=self._state_id)
        return result

    def _comparable(self, reason: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return {name: value for name, value in reason.items() if name not in self._added_later}

    def _source_failure(self, session: CallModeSession) -> dict[str, JsonValue]:
        """The recorded failure of the same attempt, or nothing if it succeeded."""
        if self._recorded is None:
            state = session.source_node_state(current_state_id=self._state_id)
            self._recorded = {}
            if type(state) is NodeStateFailed and state.error_json is not None:
                self._recorded = read_node_error(state.error_json)
        return self._recorded

    def _source_ended(self, session: CallModeSession) -> bool:
        """Whether the source attempt made no further call. Its calls are read once, and each is dropped once it is repeated."""
        if self._open_calls is None:
            self._open_calls = deque(session.source_call_ids(call_type=self._call_type, current_state_id=self._state_id))
        while self._open_calls and session.source_call_repeated(self._open_calls[0]):
            self._open_calls.popleft()
        return not self._open_calls
