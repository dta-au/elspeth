"""Transport measurements for one synchronous member-effect invocation."""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TypeGuard

from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded, LimiterWaitInterrupted, PermitWaitLoss
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue

type MemberAdmissionFailure = InvalidHTTPHeaderValue | LimiterWaitExceeded | LimiterWaitInterrupted | PermitWaitLoss


def validate_member_no_send(data: Mapping[str, object]) -> None:
    from elspeth.contracts.call_data import HTTPCallError

    interrupted = any(data == HTTPCallError.interrupted_before_send(m).to_dict() for m in HTTPCallError.interruption_messages)
    if (data == HTTPCallError.invalid_header().to_dict() or interrupted) and data["request_sent"] is False:
        return
    if data != LimiterWaitExceeded.from_audit_dict(data).to_audit_dict():
        raise AuditIntegrityError("Invalid member limiter failure")


def validate_retry_not_sent(data: Mapping[str, object]) -> None:
    """The prior dispatches were throttled. Only the last retry was unsent."""
    if (
        set(data) != {"type", "request_sent", "prior_statuses", "retry"}
        or data["type"] not in ("LimiterRetryNotSent", "HeaderRetryNotSent")
        or data["request_sent"] is not True
    ):
        raise AuditIntegrityError("Invalid member retry failure")
    statuses = data["prior_statuses"]
    retry = data["retry"]
    if not isinstance(statuses, list | tuple) or not statuses or not only_throttled(statuses) or not isinstance(retry, Mapping):
        raise AuditIntegrityError("Invalid member retry evidence")
    validate_member_no_send(retry)
    if (data["type"] == "HeaderRetryNotSent") != (retry["type"] == InvalidHTTPHeaderValue.code):
        raise AuditIntegrityError("Member retry category disagrees with its refusal")


def only_throttled(statuses: Sequence[object]) -> bool:
    """Was every earlier send turned away, so that a later unsent try leaves the whole member unsent?"""
    return all(type(status) is int and status in (429, 503) for status in statuses)


def are_error_answers(statuses: Sequence[object]) -> TypeGuard[Sequence[int]]:
    """Did every send get an HTTP error answer? A send without an answer has no status."""
    return bool(statuses) and all(type(status) is int and 400 <= status <= 599 for status in statuses)


def _sum_measured(total: float | None, value: float | None) -> float | None:
    if value is None:
        return total
    return value if total is None else total + value


@dataclass(frozen=True, slots=True)
class MemberCallTiming:
    """Provider time and limiter wait aggregated over dispatches, excluding backoff and setup.

    ``unsent`` counts the tries whose client reported that no part of the
    request left. Such a try has no status and no provider duration.
    """

    latency_ms: float | None = None
    limiter_wait_ms: float | None = None
    statuses: tuple[int | None, ...] = ()
    unsent: int = 0

    def __post_init__(self) -> None:
        for value in (self.latency_ms, self.limiter_wait_ms):
            if value is not None and (type(value) is not float or not math.isfinite(value) or value < 0):
                raise ValueError("Member call timing must be a finite non-negative float or None")
        if type(self.statuses) is not tuple or any(
            status is not None and (type(status) is not int or not 100 <= status <= 999) for status in self.statuses
        ):
            raise ValueError("Member call statuses must be HTTP status codes or None")
        if bool(self.statuses) != (self.latency_ms is not None):
            raise ValueError("Every member dispatch needs a provider duration")
        if type(self.unsent) is not int or self.unsent < 0:
            raise ValueError("The count of unsent member tries must be a non-negative integer")

    @property
    def nothing_was_sent(self) -> bool:
        """Did the client report it? A client that reports nothing also has no status, and proves nothing."""
        return self.unsent > 0 and not self.statuses

    def admission_failure(self, failure: MemberAdmissionFailure) -> dict[str, object]:
        from elspeth.contracts.call_data import HTTPCallError

        if type(failure) is InvalidHTTPHeaderValue:
            error = HTTPCallError.invalid_header()
        elif self.limiter_wait_ms is None:
            raise ValueError("Member limiter failure requires a measured wait")
        elif type(failure) is LimiterWaitInterrupted:
            error = HTTPCallError.interrupted_before_send()
        elif isinstance(failure, PermitWaitLoss):
            error = HTTPCallError.interrupted_before_send(type(failure).__name__)
        elif type(failure) is LimiterWaitExceeded:
            error = HTTPCallError.from_limiter_refusal(failure)
        else:
            raise TypeError("Expected a member admission failure")
        if not self.statuses:
            return error.to_dict()
        evidence: dict[str, object] = {
            "type": "HeaderRetryNotSent" if type(failure) is InvalidHTTPHeaderValue else "LimiterRetryNotSent",
            "request_sent": True,
            "prior_statuses": list(self.statuses),
            "retry": error.to_dict(),
        }
        validate_retry_not_sent(evidence)
        return evidence


@dataclass(slots=True)
class MemberCallMeasurements:
    total: MemberCallTiming = MemberCallTiming()


_active: ContextVar[MemberCallMeasurements | None] = ContextVar("member_call_measurements", default=None)


@contextmanager
def member_call_timing() -> Iterator[MemberCallMeasurements]:
    """Expose the current member only to transport calls inside its callback."""
    measurements = MemberCallMeasurements()
    token = _active.set(measurements)
    try:
        yield measurements
    finally:
        _active.reset(token)


def record_member_call_timing(
    *, latency_ms: float | None, limiter_wait_ms: float | None, status_code: int | None = None, unsent: bool = False
) -> None:
    """Report one provider attempt, including failures and admission-only waits.

    ``unsent`` asserts that no part of the request left. A client sets it only
    where the failure arose before the request was handed to a connection.
    """
    if unsent and latency_ms is not None:
        raise ValueError("An unsent member try has no provider duration")
    measurements = _active.get()
    if measurements is None:
        return
    statuses = () if latency_ms is None else (status_code,)
    attempt = MemberCallTiming(latency_ms, limiter_wait_ms, statuses, int(unsent))
    current = measurements.total
    measurements.total = MemberCallTiming(
        _sum_measured(current.latency_ms, attempt.latency_ms),
        _sum_measured(current.limiter_wait_ms, attempt.limiter_wait_ms),
        current.statuses + attempt.statuses,
        current.unsent + attempt.unsent,
    )
