"""RetryManager: Retry logic with tenacity integration.

Provides configurable retry behavior for transform execution:
- Exponential backoff with jitter
- Configurable max attempts
- Retryable error filtering
- Attempt tracking for Landscape

Transform execution:
    The processor invokes execute_with_retry around a transform operation.
    The transform executor opens a node state for each attempt. The optional
    on_retry callback receives the failed attempt index before retry backoff.

Configuration:
    RetryManager accepts RuntimeRetryProtocol, allowing structural typing.
    Use RuntimeRetryConfig from contracts/config for concrete instances:
    - RuntimeRetryConfig.from_settings(settings.retry) - from YAML config
    - RuntimeRetryConfig.from_policy(policy) - from plugin policies
    - RuntimeRetryConfig.default() - standard retry behavior
    - RuntimeRetryConfig.no_retry() - single attempt, no retries
"""

import time
from collections.abc import Callable
from copy import copy
from threading import Event
from typing import TypeVar

from tenacity import (
    RetryCallState,
    RetryError,
    Retrying,
    retry_if_exception,
    retry_if_not_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from elspeth.contracts.config import RuntimeRetryProtocol
from elspeth.contracts.errors import CapacityError, MaxRetriesExceeded, PluginRetryableError, RuntimePreflightFailedError
from elspeth.contracts.generation import MalformedGenerationError
from elspeth.engine.admission import CallerLatch, WorkAdmissionRefused, admit_work, confirm_user_stop

T = TypeVar("T")

# How often a wait before the next attempt renews the row's claim.
_RENEWAL_SLICE_SECONDS = 5.0


class RetryShutdownRequestedError(WorkAdmissionRefused):
    """RetryManager stopped at an explicit cooperative shutdown boundary."""


def is_transient_error(error: BaseException) -> bool:
    """Classify an error from plugin work as worth another attempt."""
    if isinstance(error, InterruptedError):
        return False
    if isinstance(error, PluginRetryableError):
        return error.retryable
    # Engine-classified transport signals (see PluginRetryableError's
    # contract): ConnectionError/TimeoutError are the Python runtime's
    # canonical transient network failures beneath provider SDKs, and
    # CapacityError is retryable by nominal classification. Bare OSError is
    # deliberately NOT here: it spans plugin bug-classes
    # (FileNotFoundError, PermissionError) that must crash, not retry.
    return isinstance(error, ConnectionError | TimeoutError | CapacityError)


class RetryManager:
    """Manages retry logic for transform execution and an LLM source's provider call.

    Uses tenacity for exponential backoff with jitter. The transform executor
    records each attempt in Landscape; an LLM source's attempts are recorded as
    calls of its source_load operation. Callers can observe scheduled retries by
    passing an on_retry callback to execute_with_retry.
    """

    def __init__(self, config: RuntimeRetryProtocol) -> None:
        """Initialize with config implementing RuntimeRetryProtocol.

        Args:
            config: Retry configuration (must implement RuntimeRetryProtocol)
        """
        self._config = config

    @property
    def max_attempts(self) -> int:
        return self._config.max_attempts

    def execute_with_retry(
        self,
        operation: Callable[[], T],
        *,
        is_retryable: Callable[[BaseException], bool],
        on_retry: Callable[[int, BaseException], None] | None = None,
        shutdown_event: Event | None = None,
        check_coordination_latch: CallerLatch | None,
        renew_claim: Callable[[], None] | None = None,
    ) -> T:
        """Execute operation with retry logic.

        Args:
            operation: Operation to execute
            is_retryable: Function to check if error is retryable
            on_retry: Optional callback called when a retry is scheduled.
                      Receives (attempt, error) where attempt is 0-based
                      (matching Landscape audit convention: first attempt = 0).
                      Only called when a retry will actually occur, never on
                      the final attempt.
            shutdown_event: Optional run-cancellation signal. When set before
                      an attempt or during retry backoff, retrying stops with
                      InterruptedError instead of sleeping out the delay.
            check_coordination_latch: The caller's authority check. With a
                      stop in hand it is asked before the stop ends the
                      retrying. Its refusal propagates as itself, also when
                      the operation asked and raised it: it is never an
                      attempt's outcome, whatever its class. None for a run
                      that no caller holds.
            renew_claim: Optional renewal of the row's claim, called while
                      waiting for the next attempt. An error it raises ends
                      the retries.

        Returns:
            Result of operation

        Raises:
            MaxRetriesExceeded: If max attempts exceeded
            Exception: If non-retryable error occurs
        """
        attempt = 0
        last_error: BaseException | None = None

        def raise_if_shutdown_requested(when: str) -> None:
            if admit_work(shutdown_event) is None:
                confirm_user_stop(check_coordination_latch)
                raise RetryShutdownRequestedError(f"shutdown requested {when}") from last_error

        def interruptible_sleep(seconds: float) -> None:
            while renew_claim is not None and seconds > 0:
                pause = min(seconds, _RENEWAL_SLICE_SECONDS)
                sleep_slice(pause)
                renew_claim()
                seconds -= pause
            sleep_slice(seconds)

        def sleep_slice(seconds: float) -> None:
            if seconds == 0:
                return
            if shutdown_event is None:
                time.sleep(seconds)
                return
            if shutdown_event.wait(timeout=seconds):
                confirm_user_stop(check_coordination_latch)
                raise RetryShutdownRequestedError("shutdown requested during retry wait") from last_error

        # Use tenacity's before_sleep hook to invoke on_retry callback.
        # This ensures callback fires ONLY when a retry is actually scheduled,
        # never on the final attempt when retries are exhausted.
        def before_sleep_handler(retry_state: RetryCallState) -> None:
            raise_if_shutdown_requested("during retry backoff")
            if on_retry:
                exc = retry_state.outcome.exception() if retry_state.outcome else None
                if exc is not None:
                    # Convert tenacity's 1-based attempt_number to 0-based for audit convention
                    on_retry(retry_state.attempt_number - 1, exc)

        def attempt_may_be_repeated(error: BaseException) -> bool:
            # Before the class is looked at: the caller's refusal can be a
            # timeout or a connection error of the caller's own.
            if check_coordination_latch is not None and check_coordination_latch.raised(error):
                return False
            return is_retryable(error)

        capacity_wait = wait_exponential_jitter(
            initial=self._config.base_delay,
            max=self._config.max_delay,
            exp_base=self._config.exponential_base,
            jitter=self._config.jitter,
        )
        generation_rejections = 0

        def retry_wait(state: RetryCallState) -> float:
            nonlocal generation_rejections
            error = state.outcome.exception() if state.outcome else None
            if isinstance(error, RuntimePreflightFailedError):
                error = error.cause
            if isinstance(error, MalformedGenerationError):
                generation_rejections += 1
                return 0.0
            if generation_rejections:
                # Adjust only the wait strategy's view. Tenacity's stop rule
                # and audit callbacks still count every dispatch.
                state = copy(state)
                state.attempt_number -= generation_rejections
            return capacity_wait(state)

        try:
            for attempt_state in Retrying(
                sleep=interruptible_sleep,
                stop=stop_after_attempt(self._config.max_attempts),
                wait=retry_wait,
                retry=retry_if_not_exception_type(InterruptedError) & retry_if_exception(attempt_may_be_repeated),
                reraise=False,  # We catch RetryError and convert to MaxRetriesExceeded
                before_sleep=before_sleep_handler if on_retry else None,
            ):
                # Asked outside the attempt. A stop, or a caller that lost its
                # authority, is not an outcome of the operation: the retry rule
                # must never see it, count it or exhaust on it.
                raise_if_shutdown_requested("before retry attempt")
                with attempt_state:
                    attempt = attempt_state.retry_state.attempt_number
                    try:
                        return operation()
                    except Exception as e:
                        last_error = e
                        raise

        except RetryError as e:
            # Retries exhausted - wrap in MaxRetriesExceeded
            # last_error is always set because RetryError means at least one attempt failed
            final_error = last_error if last_error is not None else e.last_attempt.exception()
            if final_error is None:
                raise RuntimeError("RetryError raised without captured exception") from e
            raise MaxRetriesExceeded(attempt, final_error) from e

        # Should not reach here - Retrying always returns or raises
        raise RuntimeError("Unexpected state in retry loop")  # pragma: no cover
