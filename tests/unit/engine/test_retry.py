# tests/unit/engine/test_retry.py
"""Tests for RetryManager."""

import threading

import pytest

from elspeth.contracts.config import RuntimeRetryConfig
from elspeth.contracts.errors import MaxRetriesExceeded, SchedulerLeaseLostError
from elspeth.engine.admission import CallerLatch
from elspeth.engine.retry import RetryManager


@pytest.mark.parametrize("preflight", [False, True], ids=["row", "preflight"])
def test_rejected_generations_do_not_advance_capacity_wait(monkeypatch: pytest.MonkeyPatch, preflight: bool) -> None:
    from elspeth.contracts.errors import PluginRetryableError, RuntimePreflightFailedError
    from elspeth.contracts.generation import MalformedGenerationError

    waits: list[float] = []
    retries: list[int] = []
    monkeypatch.setattr("elspeth.engine.retry.time.sleep", waits.append)
    manager = RetryManager(RuntimeRetryConfig(max_attempts=5, base_delay=1.0, max_delay=60.0, jitter=0.0, exponential_base=2.0))
    outcomes = iter(
        [
            MalformedGenerationError("json_parse_failed"),
            PluginRetryableError("busy", retryable=True),
            MalformedGenerationError("empty_completion"),
            PluginRetryableError("busy", retryable=True),
            None,
        ]
    )

    def dispatch() -> None:
        error = next(outcomes)
        if error is not None:
            if preflight:
                raise RuntimePreflightFailedError(plugin_name="llm", provider="test", cause=error)
            raise error

    manager.execute_with_retry(
        dispatch, is_retryable=lambda _: True, on_retry=lambda index, _: retries.append(index), check_coordination_latch=None
    )
    assert retries == [0, 1, 2, 3]
    assert waits == [1.0, 2.0]


def test_a_wait_for_the_next_attempt_renews_the_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pause has no upper limit, so it must not use up the time a worker may keep its row."""
    seen: list[float | str] = []
    monkeypatch.setattr("elspeth.engine.retry.time.sleep", seen.append)
    manager = RetryManager(RuntimeRetryConfig(max_attempts=2, base_delay=12.0, max_delay=12.0, jitter=0.0, exponential_base=2.0))
    outcomes = iter([ValueError("busy"), None])

    def attempt() -> None:
        seen.append("attempt")
        if error := next(outcomes):
            raise error

    manager.execute_with_retry(
        attempt, is_retryable=lambda _: True, check_coordination_latch=None, renew_claim=lambda: seen.append("renew")
    )
    assert seen == ["attempt", 5.0, "renew", 5.0, "renew", 2.0, "renew", "attempt"]


def test_a_claim_lost_during_the_wait_starts_no_further_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("elspeth.engine.retry.time.sleep", lambda _: None)
    manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=1.0, max_delay=1.0, jitter=0.0, exponential_base=2.0))
    attempts: list[None] = []

    def attempt() -> None:
        attempts.append(None)
        raise ValueError("busy")

    def lost() -> None:
        raise SchedulerLeaseLostError(work_item_id="item", lease_owner="worker", run_id="run")

    with pytest.raises(SchedulerLeaseLostError):
        manager.execute_with_retry(attempt, is_retryable=lambda _: True, check_coordination_latch=None, renew_claim=lost)
    assert len(attempts) == 1


class TestRetryManager:
    """Retry logic with tenacity."""

    def test_retry_on_retryable_error(self) -> None:
        manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=0.01, max_delay=60.0, jitter=1.0, exponential_base=2.0))

        call_count = 0

        def flaky_operation() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise ValueError("Transient error")
            return "success"

        result = manager.execute_with_retry(
            flaky_operation,
            is_retryable=lambda e: isinstance(e, ValueError),
            check_coordination_latch=None,
        )

        assert result == "success"
        assert call_count == 3

    def test_no_retry_on_non_retryable(self) -> None:
        manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=0.01, max_delay=60.0, jitter=1.0, exponential_base=2.0))

        call_count = 0

        def failing_operation() -> None:
            nonlocal call_count
            call_count += 1
            raise TypeError("Not retryable")

        with pytest.raises(TypeError):
            manager.execute_with_retry(
                failing_operation,
                is_retryable=lambda e: isinstance(e, ValueError),
                check_coordination_latch=None,
            )

        # Verify non-retryable error does NOT trigger retries - exactly 1 call
        assert call_count == 1

    def test_max_attempts_exceeded(self) -> None:
        manager = RetryManager(RuntimeRetryConfig(max_attempts=2, base_delay=0.01, max_delay=60.0, jitter=1.0, exponential_base=2.0))

        def always_fails() -> None:
            raise ValueError("Always fails")

        with pytest.raises(MaxRetriesExceeded) as exc_info:
            manager.execute_with_retry(
                always_fails,
                is_retryable=lambda e: isinstance(e, ValueError),
                check_coordination_latch=None,
            )

        assert exc_info.value.attempts == 2

    def test_on_retry_uses_zero_based_attempts(self) -> None:
        """on_retry receives 0-based attempt numbers matching audit convention.

        Landscape audit system uses 0-based attempts (first attempt = 0).
        The on_retry callback must use the same convention for consistency.
        """
        manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=0.01, max_delay=60.0, jitter=1.0, exponential_base=2.0))
        attempts: list[tuple[int, str]] = []

        call_count = 0

        def flaky_with_tracking() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise ValueError("Fail")
            return "ok"

        result = manager.execute_with_retry(
            flaky_with_tracking,
            is_retryable=lambda e: isinstance(e, ValueError),
            on_retry=lambda attempt, error: attempts.append((attempt, str(error))),
            check_coordination_latch=None,
        )

        assert result == "ok"
        assert len(attempts) == 1
        # First attempt is 0, so callback receives 0 (not 1)
        assert attempts[0][0] == 0, "on_retry should use 0-based attempt numbering"

    def test_on_retry_not_called_on_final_attempt(self) -> None:
        """on_retry should NOT fire when no retry will occur.

        With max_attempts=1, there's only one attempt and no retries possible.
        The callback should never be invoked because no retry is scheduled.
        """
        manager = RetryManager(RuntimeRetryConfig(max_attempts=1, base_delay=0.01, max_delay=60.0, jitter=1.0, exponential_base=2.0))
        attempts: list[tuple[int, BaseException]] = []

        with pytest.raises(MaxRetriesExceeded):
            manager.execute_with_retry(
                lambda: (_ for _ in ()).throw(ValueError("Fail")),
                is_retryable=lambda e: isinstance(e, ValueError),
                on_retry=lambda attempt, error: attempts.append((attempt, error)),
                check_coordination_latch=None,
            )

        assert len(attempts) == 0, "on_retry should not fire with max_attempts=1"

    def test_on_retry_not_called_on_exhausted_retries(self) -> None:
        """on_retry should NOT fire for the final failing attempt.

        With max_attempts=3 and all attempts failing, on_retry should be
        called twice (after attempts 0 and 1), but NOT after attempt 2
        because no retry will follow.
        """
        manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=0.01, max_delay=60.0, jitter=1.0, exponential_base=2.0))
        attempts: list[int] = []

        with pytest.raises(MaxRetriesExceeded):
            manager.execute_with_retry(
                lambda: (_ for _ in ()).throw(ValueError("Always fails")),
                is_retryable=lambda e: isinstance(e, ValueError),
                on_retry=lambda attempt, error: attempts.append(attempt),
                check_coordination_latch=None,
            )

        # With 3 max attempts, on_retry fires after attempts 0 and 1 (before retries 2 and 3)
        # It should NOT fire after attempt 2 (the final attempt)
        assert attempts == [0, 1], f"Expected [0, 1], got {attempts}"

    def test_shutdown_event_interrupts_retry_sleep(self) -> None:
        """A run cancellation must stop retry backoff instead of sleeping out the delay."""
        manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=30.0, max_delay=30.0, jitter=0.0, exponential_base=2.0))
        shutdown_event = threading.Event()
        call_count = 0
        failure = ValueError("transient provider failure")

        def cancelled_after_first_failure() -> None:
            nonlocal call_count
            call_count += 1
            shutdown_event.set()
            raise failure

        with pytest.raises(InterruptedError, match="shutdown requested") as caught:
            manager.execute_with_retry(
                cancelled_after_first_failure,
                is_retryable=lambda e: isinstance(e, ValueError),
                shutdown_event=shutdown_event,
                check_coordination_latch=None,
            )

        assert call_count == 1
        assert caught.value.__cause__ is failure

    @pytest.mark.parametrize("lost", ["before_the_first_attempt", "in_an_attempt", "in_the_backoff_wait"])
    def test_a_lost_authority_leaves_the_retry_as_itself(self, lost: str) -> None:
        """The same signal stops the retrying; the caller's own refusal says that it was not a user's stop."""
        manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=30.0, max_delay=30.0, jitter=0.0, exponential_base=2.0))
        shutdown_event = threading.Event()
        calls: list[int] = []

        class LeaseLost(Exception):
            pass

        def refuse() -> None:
            raise LeaseLost

        def fails_once() -> None:
            calls.append(1)
            if lost == "in_an_attempt":
                shutdown_event.set()
            else:
                threading.Timer(0.05, shutdown_event.set).start()
            raise ValueError("transient provider failure")

        if lost == "before_the_first_attempt":
            shutdown_event.set()
        with pytest.raises(LeaseLost):
            manager.execute_with_retry(
                fails_once,
                # A refusal is never an outcome of the operation, so the retry rule must not see it.
                is_retryable=lambda _error: True,
                shutdown_event=shutdown_event,
                check_coordination_latch=CallerLatch(refuse),
            )

        assert len(calls) == (0 if lost == "before_the_first_attempt" else 1)

    @pytest.mark.parametrize("max_attempts", [1, 3])
    @pytest.mark.parametrize("refusal", [TimeoutError("lease"), ConnectionError("lease"), ValueError("lease")])
    def test_a_refusal_that_the_operation_met_is_no_attempts_outcome(self, refusal: Exception, max_attempts: int) -> None:
        """The operation asks the caller too. No stop signal is set here, so only the retry rule can tell."""
        manager = RetryManager(
            RuntimeRetryConfig(max_attempts=max_attempts, base_delay=0.01, max_delay=0.1, jitter=0.0, exponential_base=2.0)
        )
        calls: list[int] = []

        def refuse() -> None:
            raise refusal

        latch = CallerLatch(refuse)

        def operation() -> None:
            calls.append(1)
            latch()

        with pytest.raises(type(refusal)) as raised:
            manager.execute_with_retry(operation, is_retryable=lambda _error: True, check_coordination_latch=latch)

        assert raised.value is refusal
        assert calls == [1]

    def test_two_workers_that_are_refused_at_once_both_leave_with_the_callers_refusal(self) -> None:
        """Each check fails with an error object of its own. Neither is counted, and both workers report the same one."""
        both_ask = threading.Barrier(2, timeout=30)

        def refuse() -> None:
            both_ask.wait()
            raise TimeoutError("lease")

        latch = CallerLatch(refuse)
        manager = RetryManager(RuntimeRetryConfig.no_retry())
        left_with: list[BaseException] = []

        def work() -> None:
            try:
                manager.execute_with_retry(latch, is_retryable=lambda _error: True, check_coordination_latch=latch)
            except Exception as exc:
                left_with.append(exc)

        workers = [threading.Thread(target=work) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=30)

        assert [type(error) for error in left_with] == [TimeoutError, TimeoutError]
        assert left_with[0] is left_with[1]
        assert latch.raised(left_with[0])

    def test_shutdown_before_backoff_does_not_emit_retry_callback(self) -> None:
        """Cancellation at the backoff boundary must not audit a retry that cannot start."""
        manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=30.0, max_delay=30.0, jitter=0.0, exponential_base=2.0))
        shutdown_event = threading.Event()
        retries: list[int] = []
        failure = ValueError("transient provider failure")

        def cancelled_after_first_failure() -> None:
            shutdown_event.set()
            raise failure

        with pytest.raises(InterruptedError, match="shutdown requested") as caught:
            manager.execute_with_retry(
                cancelled_after_first_failure,
                is_retryable=lambda e: isinstance(e, ValueError),
                on_retry=lambda attempt, _error: retries.append(attempt),
                shutdown_event=shutdown_event,
                check_coordination_latch=None,
            )

        assert retries == []
        assert caught.value.__cause__ is failure

    def test_from_policy_none_returns_no_retry(self) -> None:
        """Missing policy defaults to no-retry for safety."""
        config = RuntimeRetryConfig.from_policy(None)

        assert config.max_attempts == 1

    def test_from_policy_rejects_malformed(self) -> None:
        """Malformed policy values are rejected with ValueError (no silent clamping)."""
        with pytest.raises(ValueError, match="max_attempts must be >= 1"):
            RuntimeRetryConfig.from_policy(
                {
                    "max_attempts": -5,  # Invalid, should raise
                    "base_delay": -1,  # Also invalid
                }
            )


class TestRuntimeRetryConfig:
    """RuntimeRetryConfig validation and factories."""

    def test_from_settings_creates_config(self) -> None:
        """RetrySettings maps to RuntimeRetryConfig."""
        from elspeth.core.config import RetrySettings

        settings = RetrySettings(
            max_attempts=5,
            initial_delay_seconds=2.0,
            max_delay_seconds=120.0,
            exponential_base=3.0,
        )

        config = RuntimeRetryConfig.from_settings(settings)

        assert config.max_attempts == 5
        assert config.base_delay == 2.0
        assert config.max_delay == 120.0
        # jitter defaults to 1.0 when not specified in settings
        assert config.jitter == 1.0
        # exponential_base must be preserved (P2-2026-01-21 bug fix)
        assert config.exponential_base == 3.0

    def test_default_values(self) -> None:
        config = RuntimeRetryConfig.default()

        assert config.max_attempts == 3
        assert config.base_delay == 1.0
        assert config.max_delay == 60.0
        assert config.jitter == 1.0
        assert config.exponential_base == 2.0

    def test_invalid_max_attempts_raises(self) -> None:
        with pytest.raises(ValueError, match="max_attempts must be >= 1"):
            RuntimeRetryConfig(max_attempts=0, base_delay=1.0, max_delay=60.0, jitter=1.0, exponential_base=2.0)

        with pytest.raises(ValueError, match="max_attempts must be >= 1"):
            RuntimeRetryConfig(max_attempts=-1, base_delay=1.0, max_delay=60.0, jitter=1.0, exponential_base=2.0)

    def test_no_retry_factory(self) -> None:
        config = RuntimeRetryConfig.no_retry()

        assert config.max_attempts == 1

    def test_from_policy_with_valid_values(self) -> None:
        config = RuntimeRetryConfig.from_policy(
            {
                "max_attempts": 5,
                "base_delay": 2.0,
                "max_delay": 120.0,
                "jitter": 0.5,
                "exponential_base": 4.0,
            }
        )

        assert config.max_attempts == 5
        assert config.base_delay == 2.0
        assert config.max_delay == 120.0
        assert config.jitter == 0.5
        assert config.exponential_base == 4.0


class TestMaxRetriesExceeded:
    """MaxRetriesExceeded exception."""

    def test_preserves_attempt_count(self) -> None:
        original = ValueError("original error")
        exc = MaxRetriesExceeded(attempts=3, last_error=original)

        assert exc.attempts == 3
        assert exc.last_error is original

    def test_message_format(self) -> None:
        original = ValueError("original error")
        exc = MaxRetriesExceeded(attempts=5, last_error=original)

        # Assert exact message format, not just substring presence
        assert str(exc) == "Max retries (5) exceeded: original error"
