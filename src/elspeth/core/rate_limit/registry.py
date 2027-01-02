"""Registry for managing rate limiters."""

from __future__ import annotations

import hashlib
import random
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType
from typing import TYPE_CHECKING

from elspeth.contracts.limiter_wait import LimiterWaitClock
from elspeth.contracts.rate_limit import RateLimitPolicy, RunCallCounter, RunCallDecision, ServiceRateLimitPolicy
from elspeth.core.rate_limit.limiter import VALID_LIMITER_NAME, RateLimiter, _FifoLimiter, validate_limiter_timeout, validate_limiter_weight

_REWRITTEN_LIMITER_PREFIX = "elspeth_rl_"


def _sanitize_limiter_name(service_name: str) -> str:
    """Convert an arbitrary service name to a valid, INJECTIVE RateLimiter bucket name.

    Two services that got the same bucket name would silently share one allowance.

    - A name that already matches the grammar and does not use ELSPETH's reserved
      rewrite namespace is returned byte-identical.
    - A name that must be rewritten gets a reserved prefix, a namespace marker,
      and a hash discriminator derived from the original name.
    - A valid raw name inside the reserved rewrite namespace is escaped into its
      own namespace so it cannot intentionally collide with a rewritten invalid
      service name.
    """
    is_valid_name = VALID_LIMITER_NAME.fullmatch(service_name) is not None
    if is_valid_name and not service_name.startswith(_REWRITTEN_LIMITER_PREFIX):
        return service_name

    # Rewrite into a reserved namespace. The namespace marker separates invalid
    # raw names from valid raw names that intentionally use the reserved prefix.
    sanitized = re.sub(r"[^a-zA-Z0-9]", "_", service_name)
    if not sanitized or not sanitized[0].isalpha():
        sanitized = "svc_" + sanitized
    namespace = "valid" if is_valid_name else "invalid"
    suffix = hashlib.sha256(service_name.encode()).hexdigest()[:16]
    return f"{_REWRITTEN_LIMITER_PREFIX}{namespace}_{sanitized}_{suffix}"


if TYPE_CHECKING:
    from elspeth.contracts.config.protocols import RuntimeRateLimitProtocol, ServiceRateLimitProtocol
    from elspeth.contracts.contexts import LimiterProtocol


class _CombinedShutdownEvent(threading.Event):
    """A per-acquire view of two signals. Neither owner can cancel the other."""

    def __init__(self, first: threading.Event, second: threading.Event) -> None:
        super().__init__()
        self._first = first
        self._second = second

    def is_set(self) -> bool:
        return self._first.is_set() or self._second.is_set() or super().is_set()

    def wait(self, timeout: float | None = None) -> bool:
        # Event has no wait-any operation. Poll the second signal at the
        # limiter's cadence without creating a watcher thread per acquisition.
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            delay = 0.01 if deadline is None else min(0.01, deadline - time.monotonic())
            if delay <= 0:
                return False
            self._first.wait(delay)
        return True


def combine_shutdown_events(first: threading.Event | None, second: threading.Event | None) -> threading.Event | None:
    """Wake on either cancellation, retaining the original signal when possible."""
    if first is None:
        return second
    if second is None or first is second:
        return first
    return _CombinedShutdownEvent(first, second)


class NoOpLimiter:
    """No-op limiter when rate limiting is disabled.

    Provides the same interface as RateLimiter but does nothing.
    All operations succeed instantly without any rate limiting.
    """

    def acquire(self, weight: int = 1, timeout: float | None = None, *, shutdown_event: threading.Event | None = None) -> None:
        """No-op acquire (always succeeds instantly).

        Args:
            weight: Number of tokens to acquire (validated, then ignored)
            timeout: Maximum wait time in seconds (validated, then ignored)
        """
        validate_limiter_weight(weight)
        validate_limiter_timeout(timeout)

    def try_acquire(self, weight: int = 1) -> bool:
        """No-op try_acquire (always succeeds)."""
        validate_limiter_weight(weight)
        return True

    def close(self) -> None:
        """No-op close (nothing to clean up)."""

    def __enter__(self) -> NoOpLimiter:
        """Enter context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit context manager."""
        self.close()


@dataclass(frozen=True, slots=True)
class RunLimiter:
    """Bind cancellation to a run without changing a shared service bucket."""

    limiter: LimiterProtocol
    shutdown_event: threading.Event

    def acquire(self, weight: int = 1, timeout: float | None = None, *, shutdown_event: threading.Event | None = None) -> None:
        self.limiter.acquire(weight, timeout, shutdown_event=combine_shutdown_events(self.shutdown_event, shutdown_event))

    def try_acquire(self, weight: int = 1) -> bool:
        return self.limiter.try_acquire(weight)

    def close(self) -> None:
        self.limiter.close()

    def __enter__(self) -> RunLimiter:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: TracebackType | None) -> None:
        self.close()


@dataclass(frozen=True, slots=True)
class RunRateLimitRegistry:
    """Give all clients (including pooled workers) the run's shutdown signal."""

    registry: RateLimitRegistry
    shutdown_event: threading.Event

    def get_limiter(self, service_name: str) -> LimiterProtocol:
        limiter = self.registry.get_limiter(service_name)
        if isinstance(limiter, NoOpLimiter):
            return limiter
        return RunLimiter(limiter, self.shutdown_event)


class _SharedLimiter(_FifoLimiter):
    def __init__(self, service: str, config: ServiceRateLimitProtocol, counter: RunCallCounter) -> None:
        self._counter = counter
        self._capacity_clock = LimiterWaitClock()
        super().__init__(
            service, config.requests_per_minute, service, config.limiter_wait_seconds, None, None, cap_clock=self._capacity_clock
        )

    def _retry_after(self, weight: int, wait_slice: Callable[[], float]) -> float | None:
        with self._capacity_clock.pause():
            answer = self._counter(self._service_name, self._requests_per_minute)
        if type(answer) is not RunCallDecision:
            raise TypeError("Run call counter must return a RunCallDecision")
        return None if answer.retry_after is None else answer.retry_after + random.uniform(0, 0.25)


class RateLimitRegistry:
    """Registry that manages rate limiters per service.

    Creates limiters on demand based on configuration.
    Reuses limiter instances for the same service.
    Thread-safe for concurrent access.

    Example:
        from elspeth.contracts.config.runtime import RuntimeRateLimitConfig

        config = RuntimeRateLimitConfig.from_settings(settings.rate_limit)
        registry = RateLimitRegistry(config)

        # In external call code:
        limiter = registry.get_limiter("openai")
        limiter.acquire()
        response = call_openai()

        # Clean up when done
        registry.close()
    """

    def __init__(self, config: RuntimeRateLimitProtocol, *, counter: RunCallCounter | None = None) -> None:
        """Initialize registry with rate limit configuration.

        Args:
            config: Runtime rate limit configuration
        """
        self._config = config
        self._counter = counter
        self._limiters: dict[str, _FifoLimiter] = {}
        self._lock = threading.Lock()
        self._noop_limiter = NoOpLimiter()

    def for_run(self, shutdown_event: threading.Event) -> RunRateLimitRegistry:
        """Return a view whose limiters wake when this run shuts down."""
        return RunRateLimitRegistry(self, shutdown_event)

    def policy(self) -> RateLimitPolicy:
        """Snapshot the injected configuration independently of lazy bucket creation."""
        config = self._config
        services = []
        if config.enabled:
            for name, entry in sorted(config.services.items()):
                resolved = config.get_service_config(name)
                services.append(
                    ServiceRateLimitPolicy(
                        name=name,
                        requests_per_minute=resolved.requests_per_minute,
                        requests_per_minute_source="default" if entry.requests_per_minute is None else "entry",
                        limiter_wait_seconds=resolved.limiter_wait_seconds,
                        limiter_wait_seconds_source="default" if entry.limiter_wait_seconds is None else "entry",
                    )
                )
        return RateLimitPolicy(
            version=1,
            enabled=config.enabled,
            default_requests_per_minute=config.default_requests_per_minute,
            default_limiter_wait_seconds=config.default_limiter_wait_seconds,
            persistence_enabled=config.persistence_path is not None,
            services=tuple(services),
        )

    def get_limiter(self, service_name: str) -> LimiterProtocol:
        """Get or create a rate limiter for a service.

        Thread-safe: multiple threads can call this concurrently.

        Args:
            service_name: Name of the external service

        Returns:
            RateLimiter (or NoOpLimiter if disabled)
        """
        if not self._config.enabled:
            return self._noop_limiter

        with self._lock:
            if service_name not in self._limiters:
                service_config = self._config.get_service_config(service_name)
                if self._counter is not None:
                    shared = _SharedLimiter(service_name, service_config, self._counter)
                    self._limiters[service_name] = shared
                    return shared
                self._limiters[service_name] = RateLimiter(
                    name=_sanitize_limiter_name(service_name),
                    service_name=service_name,
                    requests_per_minute=service_config.requests_per_minute,
                    limiter_wait_seconds=service_config.limiter_wait_seconds,
                    persistence_path=self._config.persistence_path,
                )

            return self._limiters[service_name]

    def close(self) -> None:
        """Close all limiters and release resources.

        Should be called when the registry is no longer needed.
        """
        with self._lock:
            for limiter in self._limiters.values():
                limiter.close()
            self._limiters.clear()
