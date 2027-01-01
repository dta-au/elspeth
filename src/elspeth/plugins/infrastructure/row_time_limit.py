"""One rule for a row which a time or capacity limit ends.

A live run measures the time. In replay and verify no clock decides: their own
speed says nothing about the source run. The row ends where the source row made
no further call, if a limit is its recorded reason. This also holds for work of
the row's own process, such as a search pattern or a template, which makes no call.
"""

from collections import deque
from collections.abc import Callable

from pydantic import JsonValue

from elspeth.contracts.audit import NodeState, NodeStateFailed
from elspeth.contracts.call_mode import CallModeSession
from elspeth.contracts.enums import CallType, RunMode
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError, PluginRetryableError, VerifiedDocumentRetryableError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.recorded_error import read_node_error
from elspeth.contracts.results import TransformResult
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.core.landscape.data_flow.serialization import record_transform_reason
from elspeth.plugins.infrastructure.templates import TemplateError, TemplateWorkerLostError

_LIMIT_REASONS = ("retry_timeout", "poll_timeout")
# Textract gives the error of a checked document the identity of that check.
_RETRIED_ERRORS = (PluginRetryableError.__name__, VerifiedDocumentRetryableError.__name__)
# The texts of a ``TemplateError`` which the speed of the machine decides. The row records no more than its text.
_TEMPLATE_TIME_LIMITS = ("Template exceeded the CPU limit", "Template exceeded the execution time limit")


class SourceAttempt:
    """The recorded attempt at a row which replay and verify repeat. A live run has none.

    ``call_type`` is the type of the call which each request of the plugin
    records. ``added_later`` names the fields which the plugin adds to its reason
    after a limit has ended the row.
    """

    def __init__(
        self,
        *,
        session: CallModeSession | None,
        state_id: str | None,
        call_type: CallType,
        added_later: frozenset[str] = frozenset(),
    ) -> None:
        if session is not None and state_id is None:
            raise FrameworkBugError("Replay and verify need the state of the row")
        self._session = session
        self._state_id = state_id or ""
        self._call_type = call_type
        self._added_later = added_later
        self._state: NodeState | None = None
        self._recorded: dict[str, JsonValue] | None = None
        self._open_calls: deque[str] | None = None

    def stopped_before_call(self, reason: str) -> bool:
        """Whether the source attempt recorded this reason, which a row gives only before its first call."""
        if self._session is None or not self._failed_with(self._session, "reason", (reason,)):
            return False
        if not self._source_ended(self._session):
            raise AuditIntegrityError("The recorded time limit does not agree with the recorded calls")
        return True

    def time_for(self, row: PipelineRow, seconds: float) -> float | None:
        """The time which work on this row may take, or None if the source attempt did the same work in time.

        Ask only after ``stopped_before_call``. In verify an earlier node can give
        the row another content now, and the record says nothing about that.
        """
        if self._session is None or self._source_state(self._session).input_hash != stable_hash(row.to_dict()):
            return seconds
        return None

    def template_failure(self) -> TemplateError | TemplateWorkerLostError | None:
        """The failure of the template worker which ended the source attempt here, if a time limit or a lost worker did."""
        if self._session is None:
            return None
        session = self._session
        recorded = self._source_failure(session)
        lost = (TemplateWorkerLostError.__name__,)
        error: type[TemplateError | TemplateWorkerLostError] = TemplateWorkerLostError
        text = recorded["error"] if "error" in recorded else None
        if self._failed_with(session, "type", lost):
            text = recorded["exception"] if "exception" in recorded else None
        elif self._failed_with(session, "reason", ("template_rendering_failed",)) and text in _TEMPLATE_TIME_LIMITS:
            error = TemplateError
        elif not self._failed_with(session, "error_type", lost):
            return None
        if not self._source_ended(session):
            return None
        if type(text) is not str:
            raise AuditIntegrityError("The recorded loss of a template worker has no text")
        return error(text)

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

    def _failed_with(self, session: CallModeSession, name: str, values: tuple[str, ...]) -> bool:
        recorded = self._source_failure(session)
        return name in recorded and recorded[name] in values

    def _source_state(self, session: CallModeSession) -> NodeState:
        if self._state is None:
            self._state = session.source_node_state(current_state_id=self._state_id)
        return self._state

    def _source_failure(self, session: CallModeSession) -> dict[str, JsonValue]:
        """The recorded failure of the same attempt, or nothing if it succeeded."""
        if self._recorded is None:
            state = self._source_state(session)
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


LIVE_ATTEMPT = SourceAttempt(session=None, state_id=None, call_type=CallType.HTTP)


class RowTimeLimit(SourceAttempt):
    """The time limits of one attempt at a row, in seconds since ``elapsed`` began.

    ``elapsed`` is the plugin's own clock. ``reasons`` names the reasons which the
    plugin gives at its limit instead of ``retry_timeout`` and ``poll_timeout``.
    """

    def __init__(
        self,
        elapsed: Callable[[], float],
        *,
        session: CallModeSession | None,
        state_id: str | None,
        call_type: CallType,
        added_later: frozenset[str] = frozenset(),
        reasons: tuple[str, ...] = (),
    ) -> None:
        super().__init__(session=session, state_id=state_id, call_type=call_type, added_later=added_later)
        self.elapsed = elapsed
        self.now = 0.0
        self._reasons = _LIMIT_REASONS + reasons

    def reached(self, seconds: float) -> bool:
        """Whether the limit ends the row here."""
        if self._session is None:
            self.now = self.elapsed()
            return self.now >= seconds
        return self._failed_with(self._session, "reason", self._reasons) and self._source_ended(self._session)

    def retryable(self, seconds: float) -> bool:
        """Whether the limit ends this attempt here with an error for the engine to retry."""
        if self._session is None:
            return self.reached(seconds)
        return self._failed_with(self._session, "type", _RETRIED_ERRORS) and self._source_ended(self._session)

    def exceeded_by(self, wait: float, seconds: float) -> bool:
        """Whether a requested wait is longer than the time left. The record has already answered this."""
        return self._session is None and wait > seconds - self.now

    def pause(self, wait: float, seconds: float) -> float:
        """How long to wait before the next call. Replay sends nothing and does not wait."""
        if self._session is None:
            return min(wait, seconds - self.now)
        return min(wait, seconds) if self._session.mode is RunMode.VERIFY and not self.reached(seconds) else 0.0

    def allowed(self, seconds: float) -> float:
        """The limit which ended the row. The record names it where the plugin has more than one."""
        if self._session is None:
            return seconds
        recorded = self._source_failure(self._session)
        limit = recorded["max_seconds"] if "max_seconds" in recorded else None
        return limit if type(limit) is int or type(limit) is float else seconds

    def spent(self) -> float:
        """The seconds after which the limit ended the row."""
        if self._session is None:
            return self.now
        gave_time = self._failed_with(self._session, "reason", _LIMIT_REASONS)
        if not gave_time and self._session.row_has_mismatch(current_state_id=self._state_id):
            # The source row gave another reason at its limit. A call differs now, so ``confirm`` counts this row.
            return self.elapsed()
        recorded = self._source_failure(self._session)
        elapsed = recorded["elapsed_seconds"] if "elapsed_seconds" in recorded else None
        if type(elapsed) is int or type(elapsed) is float:
            return elapsed
        raise AuditIntegrityError("The recorded time limit has no valid elapsed time")
