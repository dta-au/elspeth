"""Limiter time and pre-dispatch outcomes at the shared client seam."""

import time
from datetime import UTC, datetime
from functools import partial
from unittest.mock import Mock

import pytest

from elspeth.contracts import CallStatus, CallType, errors
from elspeth.contracts.audit_protocols import CallRecorder
from elspeth.contracts.call_data import LLMCallError, RawCallPayload
from elspeth.contracts.call_governance import LLMCallGovernance
from elspeth.contracts.contexts import LimiterProtocol
from elspeth.contracts.errors import FrameworkBugError, LimiterWaitExceeded
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.limiter_wait import exclude_limiter_waits
from elspeth.plugins.infrastructure.clients.base import AuditedClientBase, CallTiming
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.mock_audit import mock_audit_authority


@pytest.mark.parametrize("outcome", [None, InterruptedError, LimiterWaitExceeded])
def test_acquire_charges_only_local_wait_even_on_interruption(monkeypatch: pytest.MonkeyPatch, outcome: type[Exception] | None) -> None:
    now = 1.25
    monkeypatch.setattr(time, "monotonic", lambda: now)
    monkeypatch.setattr(time, "perf_counter", lambda: now)
    limiter = Mock(spec=LimiterProtocol)
    client = AuditedClientBase(Mock(spec=CallRecorder), "state", "run", lambda _event: None, limiter=limiter)
    timing = CallTiming()
    with exclude_limiter_waits() as waits:

        def acquire() -> None:
            nonlocal now
            now += 10
            assert waits.waited_seconds() == 10
            if outcome is LimiterWaitExceeded:
                raise LimiterWaitExceeded("local", 10)
            if outcome is InterruptedError:
                raise InterruptedError

        limiter.acquire.side_effect = acquire
        if outcome is None:
            client._acquire_rate_limit(timing=timing)
        else:
            with pytest.raises(outcome) as failure:
                client._acquire_rate_limit(timing=timing)
            if outcome is InterruptedError:
                assert isinstance(failure.value, errors.LimiterWaitInterrupted)
                assert type(failure.value.__cause__) is InterruptedError
        now += 1
        assert waits.waited_seconds() == 10
    limiter.acquire.assert_called_once_with()
    assert timing.limiter_wait_ms == 10000.0
    assert timing.latency_ms is None


@pytest.mark.parametrize("operation", [False, True])
@pytest.mark.parametrize("admitted", [False, True])
@pytest.mark.parametrize("header,wait_ms", [(False, 2000.0), (True, None), (True, 125.0)])
def test_only_admitted_llm_attempts_are_settled(operation: bool, admitted: bool, header: bool, wait_ms: float | None) -> None:
    recorder = Mock(spec=CallRecorder)
    recorder.begin_call.side_effect = partial(begin_recording, recorder)
    record = recorder.record_operation_call if operation else recorder.record_call
    record.return_value.call_id = "outcome"
    observed: list[tuple[str, ...]] = []
    outcome_time = datetime(2026, 1, 1, tzinfo=UTC)

    def before() -> str:
        observed.append(("before",))
        return "attempt"

    def timestamp(attempt: str) -> datetime:
        observed.append(("timestamp", attempt))
        return outcome_time

    def after(attempt: str, call_id: str) -> None:
        observed.append(("after", attempt, call_id))

    client = AuditedClientBase(
        recorder,
        None if operation else "row",
        "run",
        lambda _event: None,
        operation_id="op" if operation else None,
        llm_call_governance=LLMCallGovernance(before, after, timestamp),
        **mock_audit_authority("run"),
    )
    refusal = LLMCallError.invalid_header() if header else LLMCallError.from_limiter_refusal(LimiterWaitExceeded("local", 2.0))
    client._record_call(
        call_index=0,
        call_type=CallType.LLM,
        status=CallStatus.ERROR,
        request_data=RawCallPayload({}),
        error=refusal,
        limiter_wait_ms=wait_ms,
        llm_call_attempt=client._before_llm_call() if admitted else None,
    )
    record.assert_called_once()
    assert record.call_args.kwargs["limiter_wait_ms"] == wait_ms
    assert record.call_args.kwargs["latency_ms"] is None
    assert record.call_args.kwargs["call_id"] == ("attempt" if admitted else None)
    assert record.call_args.kwargs["created_at"] == (outcome_time if admitted else None)
    assert observed == ([("before",), ("timestamp", "attempt"), ("after", "attempt", "outcome")] if admitted else [])
    with pytest.raises(FrameworkBugError, match="no admitted attempt"):
        client._record_call(
            call_index=1,
            call_type=CallType.LLM,
            status=CallStatus.ERROR,
            request_data=RawCallPayload({}),
            error=LLMCallError(type="NetworkError", message="network", retryable=True),
        )
    with pytest.raises(FrameworkBugError, match="no admitted attempt"):
        client._record_call(
            call_index=2,
            call_type=CallType.LLM,
            status=CallStatus.ERROR,
            request_data=RawCallPayload({}),
            error=refusal,
            latency_ms=0.0 if header else None,
        )
    record.assert_called_once()


def test_pre_dispatch_refusal_preserves_previous_hop_latency(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1.0
    monkeypatch.setattr(time, "perf_counter", lambda: now)
    first = CallTiming(latency_ms=250.0)
    hop = CallTiming(limiter_wait_ms=50.0)
    with pytest.raises(InvalidHTTPHeaderValue), hop.provider_call(parent=first):
        now += 0.125
        raise InvalidHTTPHeaderValue()
    assert first == CallTiming(latency_ms=250.0)
    assert hop == CallTiming(limiter_wait_ms=50.0)
