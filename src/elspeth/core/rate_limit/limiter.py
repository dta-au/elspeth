"""Rate limiter wrapper around pyrate-limiter."""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
from _thread import RLock as ThreadRLock
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Self, cast

from pyrate_limiter import (  # type: ignore[attr-defined]  # pyrate-limiter has incomplete type stubs
    AbstractClock,
    Duration,
    InMemoryBucket,
    Limiter,
    Rate,
    RateItem,
    SQLiteQueries,
)
from pyrate_limiter.buckets.sqlite_bucket import SQLiteBucket

from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.contracts.limiter_wait import limiter_wait_renewal, uncapped_run_calls

if TYPE_CHECKING:
    from types import TracebackType

    from elspeth.core.clock import MonotonicClock

# Pattern for valid rate limiter names (used in SQL table names)
VALID_LIMITER_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")

# Thread idents registered for exception suppression during cleanup.
# We track by thread ident (not name) to avoid accidental suppression of
# unrelated threads that happen to share a name.
_suppressed_thread_idents: set[int] = set()
_suppressed_lock = threading.Lock()

# Lazy hook state — installed only while suppressions are pending.
# This avoids replacing the global threading.excepthook at import time.
_original_excepthook: object = None
_hook_installed: bool = False


class _PyrateClockAdapter(AbstractClock):
    """Adapt ELSPETH's monotonic clock protocol to pyrate-limiter milliseconds."""

    def __init__(self, clock: MonotonicClock) -> None:
        self._clock = clock

    def now(self) -> int:
        return int(self._clock.monotonic() * 1000)


def _install_hook() -> None:
    """Install custom thread excepthook. Must be called with _suppressed_lock held."""
    global _original_excepthook, _hook_installed
    if not _hook_installed:
        _original_excepthook = threading.excepthook
        threading.excepthook = _custom_excepthook
        _hook_installed = True


def _uninstall_hook_if_idle() -> None:
    """Restore original excepthook if no suppressions pending. Must be called with _suppressed_lock held."""
    global _hook_installed
    if _hook_installed and not _suppressed_thread_idents:
        threading.excepthook = _original_excepthook  # type: ignore[assignment]
        _hook_installed = False


def _custom_excepthook(args: threading.ExceptHookArgs) -> None:
    """Custom thread excepthook that suppresses expected cleanup exceptions.

    pyrate-limiter's Leaker thread has a race condition where it can raise
    AssertionError when all buckets are disposed. This is benign (the thread
    is exiting anyway) but produces noisy warnings in tests.

    Suppression is narrowly scoped:
    - Only for threads registered by RateLimiter.close()
    - Only for AssertionError (the known benign exception from pyrate-limiter)
    - Logs when suppression occurs for observability
    """
    import structlog

    logger = structlog.get_logger()

    thread_ident = args.thread.ident if args.thread else None

    # Only suppress if:
    # 1. Thread is registered for suppression
    # 2. Exception is AssertionError (the known benign cleanup race)
    with _suppressed_lock:
        if thread_ident is not None and thread_ident in _suppressed_thread_idents and args.exc_type is AssertionError:
            # Remove from suppression set (one-time suppression per thread)
            _suppressed_thread_idents.discard(thread_ident)
            _uninstall_hook_if_idle()
            logger.debug(
                "Suppressed expected pyrate-limiter cleanup exception",
                thread_ident=thread_ident,
                thread_name=args.thread.name if args.thread else None,
                exc_type=args.exc_type.__name__ if args.exc_type is not None else None,
            )
            return
        # Capture original reference inside lock (may be uninstalled by another thread)
        original = _original_excepthook

    # Not a suppressed scenario, delegate to original handler
    if original is not None:
        original(args)  # type: ignore[operator]


def validate_limiter_weight(weight: object) -> None:
    """Validate a limiter token weight before any acquire attempt."""
    if type(weight) is not int:
        raise TypeError(f"weight must be int, got {type(weight).__name__}: {weight!r}")
    if weight <= 0:
        raise ValueError(f"weight must be positive, got {weight!r}")


def validate_limiter_timeout(timeout: object | None) -> None:
    """Validate a blocking acquire timeout."""
    if timeout is None:
        return
    if type(timeout) not in (int, float):
        raise TypeError(f"timeout must be int or float, got {type(timeout).__name__}: {timeout!r} — this is a bug in the calling code")
    timeout_number = cast(int | float, timeout)
    if not math.isfinite(timeout_number):
        raise ValueError(f"timeout must be finite, got {timeout!r}")
    if timeout_number < 0:
        raise ValueError(f"timeout must be non-negative, got {timeout!r}")


class _RollbackSQLiteBucket(SQLiteBucket):
    """Keep the bucket's count and subsequent write atomic across connections."""

    def put(self, item: RateItem) -> bool:
        with self.lock:
            try:
                # The library counts available slots before its INSERT starts
                # a transaction. Reserve the writer before either operation.
                self.conn.execute("BEGIN IMMEDIATE")
                granted = super().put(item)
                if not granted:
                    # A full bucket returns without writing or committing.
                    self.conn.rollback()
                return granted
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise

    def leak(self, current_timestamp: int | None = None) -> int:
        with self.lock:
            try:
                # Two leakers must not each delete the same number of expired
                # tokens. The second deletion could consume live quota.
                self.conn.execute("BEGIN IMMEDIATE")
                return super().leak(current_timestamp)
            except BaseException as exc:
                if self.conn.in_transaction:
                    self.conn.rollback()
                # An uncaught busy error stops pyrate-limiter's cleanup thread.
                # Admission already ignores expired tokens until the next pass.
                if isinstance(exc, sqlite3.OperationalError) and exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    return 0
                raise

    def flush(self) -> None:
        with self.lock:
            try:
                super().flush()
            except BaseException:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise


class _FifoLimiter(ABC):
    """Order blocking calls independently of the counter that grants them."""

    _slice_seconds = 0.25

    def __init__(
        self,
        name: str,
        requests_per_minute: int,
        service_name: str | None,
        limiter_wait_seconds: float | None,
        clock: MonotonicClock | None,
        sleep: Callable[[float], None] | None,
        *,
        cap_clock: MonotonicClock | None = None,
    ) -> None:
        validate_limiter_timeout(limiter_wait_seconds)
        if limiter_wait_seconds == 0:
            raise ValueError("limiter_wait_seconds must be positive")

        self.name = name
        self._service_name = name if service_name is None else service_name
        self._limiter_wait_seconds = limiter_wait_seconds
        self._requests_per_minute = requests_per_minute
        self._clock = clock
        self._cap_clock = cap_clock
        self._sleep = time.sleep if sleep is None else sleep
        # Enqueue and cancel independently of a contended bucket or SQLite.
        self._queue_lock = threading.Lock()
        self._waiters: deque[threading.Event] = deque()
        self._closed = False

    @abstractmethod
    def _retry_after(self, weight: int, wait_slice: Callable[[], float]) -> float | None:
        """Return None on grant, otherwise the delay until the next attempt."""

    def close(self) -> None:
        self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: TracebackType | None) -> None:
        self.close()

    def try_acquire(self, weight: int = 1) -> bool:
        """A blocking counter cannot promise an immediate answer."""
        if self._closed:
            raise RuntimeError(f"RateLimiter '{self.name}' has been closed")
        self._validate_weight(weight)
        return False

    def _monotonic(self) -> float:
        if self._clock is None:
            return time.monotonic()
        return self._clock.monotonic()

    @staticmethod
    def _validate_weight(weight: int) -> None:
        validate_limiter_weight(weight)
        if weight != 1:
            raise ValueError("One call requires exactly one permission")

    @contextmanager
    def _fifo_ticket(self) -> Iterator[threading.Event]:
        """Signal only the head and pass its turn on every exit path."""
        ticket = threading.Event()
        with self._queue_lock:
            if not self._waiters:
                ticket.set()
            self._waiters.append(ticket)
        try:
            yield ticket
        finally:
            with self._queue_lock:
                self._waiters.remove(ticket)
                if ticket.is_set() and self._waiters:
                    self._waiters[0].set()

    def acquire(self, weight: int = 1, timeout: float | None = None, *, shutdown_event: threading.Event | None = None) -> None:
        """Wait in order. The earlier deadline wins and the cap wins ties.

        Shutdown interrupts even a racing grant. Zero timeout uses try_acquire.
        """
        if self._closed:
            raise RuntimeError(f"RateLimiter '{self.name}' has been closed")
        self._validate_weight(weight)
        validate_limiter_timeout(timeout)

        def check_shutdown() -> None:
            if shutdown_event is not None and shutdown_event.is_set():
                raise InterruptedError("shutdown requested during rate-limit acquisition")

        check_shutdown()
        if timeout == 0:
            acquired = self.try_acquire(weight)
            check_shutdown()
            if acquired:
                return
            raise TimeoutError(f"Failed to acquire {weight} tokens within {timeout}s timeout")
        cap = None if self._cap_clock is not None and uncapped_run_calls.get() else self._limiter_wait_seconds
        if cap is None and timeout is None and weight > self._requests_per_minute:
            raise ValueError(f"weight {weight} exceeds window capacity {self._requests_per_minute}")

        # The service's cap clock can pause for unanswered admission, including for followers.
        start = self._monotonic()
        deadline = None if timeout is None else start + timeout
        cap_start = start if self._cap_clock is None else self._cap_clock.monotonic()

        def wait_slice() -> float:
            # Bound each lock and SQLite busy wait independently so shutdown
            # can interrupt contention without renewing the caller's budget.
            check_shutdown()
            now = self._monotonic()
            remaining = deadline - now if deadline is not None else math.inf
            if cap is not None:
                left = cap_start + cap - (now if self._cap_clock is None else self._cap_clock.monotonic())
                if left <= 0 and left <= remaining:
                    raise LimiterWaitExceeded(self._service_name, cap)
                remaining = min(remaining, left)
            if remaining <= 0:
                raise TimeoutError(f"Failed to acquire {weight} tokens within {timeout}s timeout")
            return min(self._slice_seconds, remaining)

        renew_claim = limiter_wait_renewal()
        poll = cap is not None or deadline is not None or shutdown_event is not None or renew_claim is not None
        retry_at = None
        with self._fifo_ticket() as ticket:
            while True:
                if renew_claim is not None:
                    renew_claim()
                if self._closed:
                    raise RuntimeError(f"RateLimiter '{self.name}' has been closed")
                if not ticket.is_set():
                    ticket.wait(wait_slice() if poll else None)
                    continue
                delay = 0.0 if retry_at is None else retry_at - self._monotonic()
                if delay <= 0:
                    wait_slice()
                    retry = self._retry_after(weight, wait_slice)
                    if retry is None:
                        check_shutdown()
                        return
                    retry_at = self._monotonic() + retry if retry > self._slice_seconds else None
                    delay = retry
                delay = min(delay, wait_slice())
                if shutdown_event is None:
                    self._sleep(delay)
                elif shutdown_event.wait(delay):
                    raise InterruptedError("shutdown requested during rate-limit acquisition")


class RateLimiter(_FifoLimiter):
    """Rate limiter for external API calls.

    Wraps pyrate-limiter with sensible defaults and optional
    SQLite persistence for cross-process rate limiting.

    Blocking requests on one instance take turns in FIFO order. Only the
    head may consume tokens, even when a lighter request would fit. SQLite
    shares quota across processes, but each instance has its own queue.
    There is no ordering guarantee across instances or processes.

    Example:
        limiter = RateLimiter("openai", requests_per_minute=60)

        # Blocking acquire (waits if needed)
        limiter.acquire()
        call_openai_api()

        # Non-blocking check
        if limiter.try_acquire():
            call_openai_api()
        else:
            handle_rate_limit()

        # Context manager usage
        with RateLimiter("api", requests_per_minute=60) as limiter:
            limiter.acquire()
            call_api()
    """

    def __init__(
        self,
        name: str,
        requests_per_minute: int,
        persistence_path: str | None = None,
        window_ms: int | Duration | None = None,
        clock: MonotonicClock | None = None,
        sleep: Callable[[float], None] | None = None,
        *,
        service_name: str | None = None,
        limiter_wait_seconds: float | None = None,
    ) -> None:
        """Initialize rate limiter.

        Args:
            name: Identifier for this rate limiter (used as bucket key).
                Must start with a letter and contain only alphanumeric
                characters and underscores.
            requests_per_minute: Maximum requests allowed per window.
                Defaults to per-minute behavior. Must be greater than 0.
            persistence_path: Optional SQLite database path for persistence
            window_ms: Optional window override in milliseconds.
                Defaults to Duration.MINUTE.
            clock: Optional monotonic clock for deterministic in-memory tests.
                Not supported with SQLite persistence because persisted bucket
                timestamps must be comparable across processes.
            sleep: Optional sleep function paired with clock-driven tests for
                blocking acquire().
            service_name: Original service identifier for refusals when the
                registry rewrites the bucket name for persistence.
            limiter_wait_seconds: Operator wait cap, uncapped by default.

        Raises:
            ValueError: If name is invalid or rate limit is not positive.
        """
        # Validate name - used in SQL table names, so must be safe
        if not VALID_LIMITER_NAME.fullmatch(name):
            msg = (
                f"Invalid rate limiter name: {name!r}. "
                "Name must start with a letter and contain only "
                "alphanumeric characters and underscores."
            )
            raise ValueError(msg)

        # Validate rate limit
        if requests_per_minute <= 0:
            msg = f"requests_per_minute must be positive, got {requests_per_minute}"
            raise ValueError(msg)
        if clock is not None and persistence_path is not None:
            msg = "clock injection is only supported for in-memory rate limiters"
            raise ValueError(msg)
        super().__init__(name, requests_per_minute, service_name, limiter_wait_seconds, clock, sleep)
        self._persistence_path = persistence_path
        self._window_ms = int(Duration.MINUTE if window_ms is None else window_ms)
        self._conn: sqlite3.Connection | None = None
        self._sqlite_bucket_lock: ThreadRLock | None
        self._lock = threading.Lock()

        # Single rate - sliding window
        if self._window_ms <= 0:
            msg = f"window_ms must be positive, got {self._window_ms}"
            raise ValueError(msg)

        rates: list[Rate] = [Rate(requests_per_minute, self._window_ms)]

        try:
            # Create bucket (persistent or in-memory)
            if persistence_path:
                Path(persistence_path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                self._conn = sqlite3.connect(persistence_path, check_same_thread=False)
                self._conn.execute("PRAGMA synchronous=FULL")
                table_name = f"ratelimit_{name}"
                self._conn.execute(SQLiteQueries.CREATE_BUCKET_TABLE.format(table=table_name))
                self._conn.commit()
                self._bucket: InMemoryBucket | SQLiteBucket = _RollbackSQLiteBucket(
                    rates=rates,
                    conn=self._conn,
                    table=table_name,
                )
                self._sqlite_bucket_lock = self._bucket.lock
                self._sqlite_busy_timeout_ms: int | None = int(self._conn.execute("PRAGMA busy_timeout").fetchone()[0])
            else:
                self._bucket = InMemoryBucket(rates=rates)
                self._sqlite_bucket_lock = None
                self._sqlite_busy_timeout_ms = None

            # Single limiter with per-minute rate. The wrapper owns blocking by
            # polling try_acquire(), so configure pyrate-limiter in non-blocking
            # mode once instead of mutating limiter flags on every acquire attempt.
            # Omit the clock argument in production so pyrate-limiter keeps its
            # wall-clock behavior; inject the adapter only for deterministic
            # in-memory tests.
            if clock is None:
                self._limiter = Limiter(self._bucket, max_delay=None, raise_when_fail=False)
            else:
                self._limiter = Limiter(
                    self._bucket,
                    clock=_PyrateClockAdapter(clock),
                    max_delay=None,
                    raise_when_fail=False,
                )
        except BaseException:
            if self._conn is not None:
                self._conn.close()
            raise

    _slice_seconds = 0.01
    _validate_weight = staticmethod(validate_limiter_weight)

    def _retry_after(self, weight: int, wait_slice: Callable[[], float]) -> float | None:
        return None if self._attempt(weight, wait_slice) else self._slice_seconds

    def _attempt(self, weight: int, wait_slice: Callable[[], float] | None) -> bool:
        """Try once. Only a FIFO head supplies a wait budget for contention."""
        if not self._lock.acquire(timeout=0 if wait_slice is None else wait_slice()):
            return False
        try:
            if wait_slice is None:
                if not self._queue_lock.acquire(blocking=False):
                    return False
                try:
                    if self._waiters:
                        return False
                finally:
                    self._queue_lock.release()

            # Recheck the budget after the mutex wait, including in memory.
            remaining = 0.0 if wait_slice is None else wait_slice()
            bucket_lock = self._sqlite_bucket_lock
            if bucket_lock is None:
                return bool(self._limiter.try_acquire(self.name, weight=weight))
            if not bucket_lock.acquire(timeout=remaining):
                return False
            try:
                conn = self._conn
                if conn is None:
                    raise RuntimeError(f"RateLimiter '{self.name}' has been closed")
                busy_ms = 0 if wait_slice is None else max(1, math.ceil(wait_slice() * 1000))
                try:
                    conn.execute(f"PRAGMA busy_timeout = {busy_ms}")
                    return bool(self._limiter.try_acquire(self.name, weight=weight))
                except BaseException as exc:
                    if conn.in_transaction:
                        conn.rollback()
                    if isinstance(exc, sqlite3.OperationalError) and exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                        return False
                    raise
                finally:
                    # The leaker shares this connection. Restore its normal
                    # busy timeout before releasing the bucket lock.
                    conn.execute(f"PRAGMA busy_timeout = {self._sqlite_busy_timeout_ms}")
            finally:
                bucket_lock.release()
        finally:
            self._lock.release()

    def try_acquire(self, weight: int = 1) -> bool:
        """Try to acquire tokens without blocking.

        Args:
            weight: Number of tokens to acquire (default 1)

        Returns:
            False if quota is exhausted, a waiter is queued or the bucket is busy.
        """
        if self._closed:
            raise RuntimeError(f"RateLimiter '{self.name}' has been closed")
        self._validate_weight(weight)
        return self._attempt(weight, None)

    def close(self) -> None:
        """Close the rate limiter and release resources."""
        if self._closed:
            return
        self._closed = True
        # Get reference to the leaker thread before disposing.
        # pyrate-limiter's BucketFactory._leaker is the background thread that
        # drains bucket tokens. It is declared as a class-level attribute on
        # BucketFactory (`_leaker: Optional[Leaker] = None`), so it is always
        # present on the pinned library version — None when no leaker has been
        # scheduled, a Leaker thread otherwise. We access it directly: if a
        # future pyrate-limiter version removes the attribute, that is an
        # interface violation we want to surface loudly at upgrade time, not
        # silence into a permanently-skipped cleanup path.
        leaker = self._limiter.bucket_factory._leaker
        leaker_ident: int | None = None
        if leaker is not None and leaker.is_alive() and leaker.ident is not None:
            leaker_ident = leaker.ident  # Capture before it can become None
            # Register thread ident for exception suppression and install
            # the custom excepthook. pyrate-limiter has a race condition that
            # causes AssertionError during cleanup - this is benign but noisy.
            # We register by ident (not name) to avoid accidentally suppressing
            # unrelated threads that share a name.
            with _suppressed_lock:
                _suppressed_thread_idents.add(leaker_ident)
                _install_hook()

        # Dispose bucket from limiter
        # This deregisters it from the leaker thread
        self._limiter.dispose(self._bucket)

        # Wait for leaker thread to exit
        # The pyrate-limiter Leaker thread has a race condition where it can fail
        # with an assertion error if we close too quickly. We suppress that
        # exception via the custom excepthook above.
        if leaker is not None and leaker_ident is not None:
            # Wait up to 50ms for thread to exit
            leaker.join(timeout=0.05)
            # Clean up suppression registration after join completes.
            # If the thread raised AssertionError, the hook already removed it (discard is safe).
            # If the thread exited cleanly, we remove it here to prevent stale idents.
            # Uninstall the hook if no more suppressions are pending.
            with _suppressed_lock:
                _suppressed_thread_idents.discard(leaker_ident)
                _uninstall_hook_if_idle()

        if self._conn is not None:
            self._conn.close()
            self._conn = None
