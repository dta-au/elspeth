"""One rule decides where a time or capacity limit ends a row, from the clock or from the source run."""

from __future__ import annotations

import importlib
import json
import pkgutil
import signal
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from multiprocessing.context import SpawnProcess as Process
from typing import Any
from unittest.mock import Mock

import pytest

import elspeth
from elspeth.contracts.audit import NodeStateCompleted, NodeStateFailed
from elspeth.contracts.enums import CallType, NodeStateStatus, RunMode
from elspeth.contracts.errors import (
    AuditIntegrityError,
    BatchDeliveryTimeout,
    BucketRegionRetryableError,
    CapacityError,
    FrameworkBugError,
    LimiterWaitExceeded,
    PayloadNotYetVisibleError,
    PluginRetryableError,
)
from elspeth.contracts.generation import LLMClientError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.results import TransformResult
from elspeth.engine.orchestrator.call_mode_session import AuditedCallModeSession
from elspeth.plugins.infrastructure.clients.retrieval.base import RetrievalError
from elspeth.plugins.infrastructure.row_time_limit import _RETRIED_ERRORS, _TEMPLATE_TIME_LIMITS, LIVE_ATTEMPT, RowTimeLimit, SourceAttempt
from elspeth.plugins.infrastructure.templates import TemplateError, TemplateWorkerLostError, _render_timeout_error, _worker_death
from elspeth.plugins.transforms.web_scrape_errors import WebScrapeError
from elspeth.testing import make_pipeline_row

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_ENDED: dict[str, Any] = {"reason": "retry_timeout", "elapsed_seconds": 7.5}


def _clock_not_read() -> float:
    raise AssertionError("The clock must not decide")


def _session(mode: RunMode, error: dict[str, Any] | None, *, further: bool = False, mismatch: bool = False) -> Mock:
    session = Mock(spec=AuditedCallModeSession)
    session.mode = mode
    state = {
        "state_id": "source",
        "token_id": "token",
        "node_id": "node",
        "step_index": 1,
        "attempt": 0,
        "claim_first_attempt": 0,
        "input_hash": stable_hash({"a": 1}),
        "started_at": _NOW,
        "completed_at": _NOW,
        "duration_ms": 1.0,
    }
    session.source_node_state.return_value = (
        NodeStateCompleted(**state, status=NodeStateStatus.COMPLETED, output_hash="b" * 64)
        if error is None
        else NodeStateFailed(**state, status=NodeStateStatus.FAILED, error_json=json.dumps(error))
    )
    session.source_call_ids.return_value = ("first", "last")
    session.source_call_repeated.side_effect = lambda call_id: call_id == "first" or not further
    session.row_has_mismatch.return_value = mismatch
    return session


def _limit(session: Mock | None, elapsed: Callable[[], float] = _clock_not_read, **options: Any) -> RowTimeLimit:
    return RowTimeLimit(elapsed, session=session, state_id="state", call_type=CallType.HTTP, **options)


def _failure(**reason: Any) -> TransformResult:
    return TransformResult.error({**_ENDED, **reason}, retryable=False)


_BOTH = pytest.mark.parametrize("mode", [RunMode.REPLAY, RunMode.VERIFY])


def test_a_live_row_ends_by_the_clock() -> None:
    times = iter([4.0, 10.0])
    limit = _limit(None, lambda: next(times))
    assert not limit.reached(10)
    assert (limit.pause(3, 10), limit.pause(8, 10)) == (3, 6)
    assert (limit.exceeded_by(6, 10), limit.exceeded_by(6.5, 10)) == (False, True)
    assert limit.reached(10)
    assert limit.spent() == 10.0
    result = _failure()
    assert limit.confirm(result) is result


def test_a_live_attempt_ends_by_the_clock() -> None:
    times = iter([4.0, 10.0])
    limit = _limit(None, lambda: next(times))
    assert [limit.retryable(10), limit.retryable(10)] == [False, True]


@_BOTH
@pytest.mark.parametrize("reason", ["retry_timeout", "poll_timeout"])
def test_a_row_ends_after_the_last_source_call(mode: RunMode, reason: str) -> None:
    session = _session(mode, {**_ENDED, "reason": reason})
    limit = _limit(session)
    assert limit.reached(0)
    assert not limit.retryable(0)
    assert limit.spent() == 7.5
    session.source_call_ids.assert_called_once_with(call_type=CallType.HTTP, current_state_id="state")
    session.source_node_state.assert_called_once_with(current_state_id="state")


@_BOTH
@pytest.mark.parametrize(("recorded", "allowed"), [({"max_seconds": 600}, 600), ({}, 3600), ({"max_seconds": "600"}, 3600)])
def test_the_record_names_the_limit_that_ended_the_row(mode: RunMode, recorded: dict[str, Any], allowed: float) -> None:
    assert _limit(None).allowed(3600) == 3600
    assert _limit(_session(mode, {**_ENDED, **recorded})).allowed(3600) == allowed


@_BOTH
def test_the_calls_of_the_source_row_are_read_once(mode: RunMode) -> None:
    calls = [f"call-{index}" for index in range(100)]
    repeated: set[str] = set()
    session = _session(mode, _ENDED)
    session.source_call_ids.return_value = tuple(calls)
    session.source_call_repeated.side_effect = repeated.__contains__
    limit = _limit(session)
    for call in calls:
        assert not limit.reached(0)
        repeated.add(call)
    assert limit.reached(0)
    session.source_call_ids.assert_called_once_with(call_type=CallType.HTTP, current_state_id="state")
    # One question per call and one per time the limit is asked.
    assert session.source_call_repeated.call_count == 2 * len(calls)


@_BOTH
@pytest.mark.parametrize(
    ("error", "further"),
    [(_ENDED, True), (None, False), ({"reason": "api_error", "elapsed_seconds": 7.5}, False), ({"type": "PluginRetryableError"}, False)],
    ids=["further-call", "completed", "other-reason", "exception"],
)
def test_a_row_goes_on_unless_a_limit_ended_it_here(mode: RunMode, error: dict[str, Any] | None, further: bool) -> None:
    limit = _limit(_session(mode, error, further=further))
    assert not limit.reached(0)
    assert not limit.exceeded_by(100, 0)


@_BOTH
@pytest.mark.parametrize(
    ("error", "further", "ends"),
    [
        ({"type": "PluginRetryableError"}, False, True),
        ({"type": "PluginRetryableError"}, True, False),
        ({"type": "VerifiedDocumentRetryableError"}, False, True),
        ({"type": "VerifiedDocumentRetryableError"}, True, False),
        ({"type": "BucketRegionRetryableError"}, False, False),
        ({"type": "ValueError"}, False, False),
        (_ENDED, False, False),
    ],
)
def test_an_attempt_is_retried_only_if_the_source_attempt_was(mode: RunMode, error: dict[str, Any], further: bool, ends: bool) -> None:
    assert _limit(_session(mode, error, further=further)).retryable(0) is ends


# Errors which the engine retries and no plugin raises when its own limit ends an attempt.
_FAILED_CALLS = (LLMClientError, RetrievalError, WebScrapeError)
_OTHER_ENDINGS = {
    BatchDeliveryTimeout: "The engine stopped waiting for the worker. Verify reports that the worker was in time.",
    BucketRegionRetryableError: "The check before the document failed, so there was no polling.",
    CapacityError: "A plugin retries it itself and gives a reason at its limit.",
    LimiterWaitExceeded: "The rate limiter refused a call. The refusal is itself a recorded call.",
    PayloadNotYetVisibleError: "Storage does not show a recorded file yet. The engine does not repeat the call, so the row ends there.",
    TemplateWorkerLostError: "The process of a template ended. ``SourceAttempt.template_failure`` repeats it.",
}


def _errors_to_retry() -> Iterator[type[BaseException]]:
    """Every error class of the engine and its plugins which ``RowProcessor`` retries."""
    packages = tuple(f"elspeth.{name}" for name in ("contracts", "core", "engine", "plugins"))
    for module in pkgutil.walk_packages(elspeth.__path__, "elspeth."):
        if module.name.startswith(packages):
            importlib.import_module(module.name)
    pending: list[type[BaseException]] = [PluginRetryableError, ConnectionError, TimeoutError, CapacityError]
    while pending:
        error = pending.pop()
        pending.extend(error.__subclasses__())
        if error.__module__.startswith(packages):
            yield error


def test_each_error_to_retry_is_known_to_the_limit_or_ends_a_row_otherwise() -> None:
    """A new error class belongs in ``_RETRIED_ERRORS`` if a plugin raises it, or an attempt stores it, at its limit.

    This test has two limits. The reasons in ``_OTHER_ENDINGS`` were found by reading, and no test runs them.
    A new subclass of ``_FAILED_CALLS`` is accepted without a question.
    """
    found = {error for error in _errors_to_retry() if not issubclass(error, _FAILED_CALLS)}
    assert {error.__name__ for error in found - _OTHER_ENDINGS.keys()} == set(_RETRIED_ERRORS)
    assert found >= _OTHER_ENDINGS.keys()


@_BOTH
def test_a_plugin_can_name_other_reasons_for_its_limit(mode: RunMode) -> None:
    recorded = {"reason": "json_parse_failed", "attempts": 1}
    assert not _limit(_session(mode, recorded)).reached(0)
    assert _limit(_session(mode, recorded), reasons=("json_parse_failed",)).reached(0)
    assert not _limit(_session(mode, recorded, further=True), reasons=("json_parse_failed",)).reached(0)
    assert _limit(_session(mode, _ENDED), reasons=("json_parse_failed",)).reached(0)


# --- Work without a call ----------------------------------------------------

_LOST = {"type": "TemplateWorkerLostError", "exception": "lost"}
_SLOW_TEMPLATE = {"reason": "template_rendering_failed", "error": _TEMPLATE_TIME_LIMITS[0]}


def _source(session: Mock) -> SourceAttempt:
    return SourceAttempt(session=session, state_id="state", call_type=CallType.HTTP)


def test_the_texts_of_the_template_limits_are_those_of_the_template_worker() -> None:
    spent = Mock(spec=Process, exitcode=-signal.SIGXCPU)
    errors = (_worker_death(spent, rendering=True), _render_timeout_error(cpu_used_seconds=100.0))
    assert [type(error) for error in errors] == [TemplateError, TemplateError]
    assert tuple(str(error) for error in errors) == _TEMPLATE_TIME_LIMITS


def test_a_live_attempt_has_no_record() -> None:
    assert not LIVE_ATTEMPT.stopped_before_call("regex_timeout")
    assert LIVE_ATTEMPT.template_failure() is None
    assert LIVE_ATTEMPT.time_for(make_pipeline_row({"a": 1}), 5.0) == 5.0


@_BOTH
def test_a_row_stops_before_its_first_call_only_for_the_recorded_reason(mode: RunMode) -> None:
    recorded = {"reason": "regex_timeout"}
    assert _source(_session(mode, recorded)).stopped_before_call("regex_timeout")
    assert not _source(_session(mode, {"reason": "no_regex_match"})).stopped_before_call("regex_timeout")
    assert not _source(_session(mode, None)).stopped_before_call("regex_timeout")
    with pytest.raises(AuditIntegrityError, match="recorded calls"):
        _source(_session(mode, recorded, further=True)).stopped_before_call("regex_timeout")


@_BOTH
def test_only_work_on_the_recorded_row_has_no_time_limit(mode: RunMode) -> None:
    """The source attempt did the same work in time. It says nothing about other content, which an earlier node can give in verify."""
    source = _source(_session(mode, None))
    assert source.time_for(make_pipeline_row({"a": 1}), 5.0) is None
    assert source.time_for(make_pipeline_row({"a": 2}), 5.0) == 5.0


@_BOTH
@pytest.mark.parametrize(
    ("recorded", "error"),
    [
        (_LOST, TemplateWorkerLostError),
        ({"reason": "retry_exhausted", "error_type": "TemplateWorkerLostError", "error": "lost"}, TemplateWorkerLostError),
        *(({**_SLOW_TEMPLATE, "error": text}, TemplateError) for text in _TEMPLATE_TIME_LIMITS),
    ],
)
def test_a_recorded_failure_of_the_template_worker_is_repeated(
    mode: RunMode, recorded: dict[str, Any], error: type[TemplateError | TemplateWorkerLostError]
) -> None:
    failure = _source(_session(mode, recorded)).template_failure()
    assert type(failure) is error
    assert str(failure) in recorded.values()
    assert _source(_session(mode, recorded, further=True)).template_failure() is None


@_BOTH
@pytest.mark.parametrize(
    "recorded",
    [
        None,
        _ENDED,
        {"type": "ValueError", "exception": "lost"},
        {"reason": "template_rendering_failed", "error": "Undefined variable: 'x'"},
    ],
    ids=["completed", "other-reason", "other-error", "template-of-the-row"],
)
def test_no_other_failure_is_taken_for_one_of_the_template_worker(mode: RunMode, recorded: dict[str, Any] | None) -> None:
    assert _source(_session(mode, recorded)).template_failure() is None


@_BOTH
@pytest.mark.parametrize("recorded", [{"type": "TemplateWorkerLostError"}, {**_LOST, "exception": 9}])
def test_a_lost_template_worker_needs_its_text(mode: RunMode, recorded: dict[str, Any]) -> None:
    with pytest.raises(AuditIntegrityError, match="has no text"):
        _source(_session(mode, recorded)).template_failure()


def test_only_verify_waits_and_only_before_another_call() -> None:
    assert _limit(_session(RunMode.REPLAY, _ENDED, further=True)).pause(3, 10) == 0
    assert _limit(_session(RunMode.VERIFY, _ENDED, further=True)).pause(3, 10) == 3
    assert _limit(_session(RunMode.VERIFY, _ENDED, further=True)).pause(30, 10) == 10
    assert _limit(_session(RunMode.VERIFY, _ENDED)).pause(3, 10) == 0


@_BOTH
def test_the_reason_must_be_the_recorded_one(mode: RunMode) -> None:
    result = _failure()
    assert _limit(_session(mode, _ENDED)).confirm(result) is result
    for recorded in ({**_ENDED, "field": "b"}, {**_ENDED, "elapsed_seconds": 8.5}, {**_ENDED, "reason": "poll_timeout"}):
        with pytest.raises(AuditIntegrityError, match="does not agree"):
            _limit(_session(mode, recorded)).confirm(result)


def test_only_the_named_fields_may_be_added_later() -> None:
    session = _session(RunMode.REPLAY, {**_ENDED, "rejected_attempts": 2})
    result = _failure()
    assert _limit(session, added_later=frozenset({"rejected_attempts"})).confirm(result) is result
    with pytest.raises(AuditIntegrityError, match="does not agree"):
        _limit(session, added_later=frozenset({"other"})).confirm(result)


def test_verify_counts_a_row_which_ends_elsewhere_after_a_different_call() -> None:
    session = _session(RunMode.VERIFY, {**_ENDED, "field": "a"}, mismatch=True)
    result = _failure(field="b")
    assert _limit(session).confirm(result) is result
    session.record_row_mismatch.assert_called_once_with(current_state_id="state")

    replayed = _session(RunMode.REPLAY, {**_ENDED, "field": "a"}, mismatch=True)
    with pytest.raises(AuditIntegrityError, match="does not agree"):
        _limit(replayed).confirm(result)


@pytest.mark.parametrize("elapsed", [None, "7.5", True])
def test_the_recorded_time_must_be_a_number(elapsed: object) -> None:
    recorded = {"reason": "retry_timeout"} if elapsed is None else {"reason": "retry_timeout", "elapsed_seconds": elapsed}
    with pytest.raises(AuditIntegrityError, match="no valid elapsed time"):
        _limit(_session(RunMode.REPLAY, recorded)).spent()


def test_another_ending_after_a_different_call_is_measured() -> None:
    """The source row gave a reason without a time. Only a call which differs now can end the row with ``retry_timeout``."""
    recorded = {"reason": "json_parse_failed", "attempts": 1}
    changed = _session(RunMode.VERIFY, recorded, mismatch=True)
    assert _limit(changed, lambda: 3.0, reasons=("json_parse_failed",)).spent() == 3.0
    with pytest.raises(AuditIntegrityError, match="no valid elapsed time"):
        _limit(_session(RunMode.VERIFY, recorded), reasons=("json_parse_failed",)).spent()
    with pytest.raises(AuditIntegrityError, match="no valid elapsed time"):
        _limit(_session(RunMode.VERIFY, {"reason": "retry_timeout"}, mismatch=True)).spent()


def test_misuse_is_a_bug() -> None:
    session = _session(RunMode.REPLAY, _ENDED)
    with pytest.raises(FrameworkBugError, match="state of the row"):
        RowTimeLimit(_clock_not_read, session=session, state_id=None, call_type=CallType.HTTP)
    with pytest.raises(FrameworkBugError, match="with an error"):
        _limit(session).confirm(TransformResult.success(make_pipeline_row({"a": 1}), success_reason={"action": "test"}))
