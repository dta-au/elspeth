"""RetryManager: Retry logic with tenacity integration.

Provides configurable retry behavior for transform execution:
- Exponential backoff with jitter
- Configurable max attempts
- Retryable error filtering
- Attempt tracking for Landscape

Integration Point (Phase 5):
    The RowProcessor should use RetryManager.execute_with_retry() around
    transform execution. Each retry attempt must be auditable with the key
    (run_id, row_id, transform_seq, attempt). The on_retry callback should
    call recorder.record_retry_attempt() to audit each attempt, ensuring
    complete traceability of transient failures and recovery.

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
from elspeth.contracts.errors import MaxRetriesExceeded
from elspeth.engine.admission import WorkAdmissionRefused, admit_work

T = TypeVar("T")


class RetryShutdownRequestedError(WorkAdmissionRefused):
    """RetryManager stopped at an explicit cooperative shutdown boundary."""


class RetryManager:
    """Manages retry logic for transform execution.

    Uses tenacity for exponential backoff with jitter.
    Integrates with Landscape for attempt tracking.

    Example:
        from elspeth.contracts.config import RuntimeRetryConfig

        manager = RetryManager(RuntimeRetryConfig(max_attempts=3, base_delay=1.0, max_delay=60.0, jitter=1.0, exponential_base=2.0))

        result = manager.execute_with_retry(
            operation=lambda: transform.process(row, ctx),
            is_retryable=lambda e: e.retryable,
            on_retry=lambda attempt, error: recorder.record_attempt(attempt, error),
        )
    """

    def __init__(self, config: RuntimeRetryProtocol) -> None:
        """Initialize with config implementing RuntimeRetryProtocol.

        Args:
            config: Retry configuration (must implement RuntimeRetryProtocol)
        """
        self._config = config

    def execute_with_retry(
        self,
        operation: Callable[[], T],
        *,
        is_retryable: Callable[[BaseException], bool],
        on_retry: Callable[[int, BaseException], None] | None = None,
        shutdown_event: Event | None = None,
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
                raise RetryShutdownRequestedError(f"shutdown requested {when}") from last_error

        def interruptible_sleep(seconds: float) -> None:
            if shutdown_event is None:
                time.sleep(seconds)
                return
            if shutdown_event.wait(timeout=seconds):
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

        try:
            for attempt_state in Retrying(
                sleep=interruptible_sleep,
                stop=stop_after_attempt(self._config.max_attempts),
                wait=wait_exponential_jitter(
                    initial=self._config.base_delay,
                    max=self._config.max_delay,
                    exp_base=self._config.exponential_base,
                    jitter=self._config.jitter,
                ),
                retry=retry_if_not_exception_type(InterruptedError) & retry_if_exception(is_retryable),
                reraise=False,  # We catch RetryError and convert to MaxRetriesExceeded
                before_sleep=before_sleep_handler if on_retry else None,
            ):
                with attempt_state:
                    attempt = attempt_state.retry_state.attempt_number
                    try:
                        raise_if_shutdown_requested("before retry attempt")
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
