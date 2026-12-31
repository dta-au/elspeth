"""Tests for rate limiter."""

from __future__ import annotations

import ast
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.limiter_wait import renew_claim_during_limiter_waits
from tests.helpers.deadline_waits import long_sqlite_wait


def _locks_available_from_another_thread(limiter: object) -> tuple[bool, bool]:
    from elspeth.core.rate_limit import RateLimiter

    assert isinstance(limiter, RateLimiter)
    bucket_lock = limiter._sqlite_bucket_lock
    assert bucket_lock is not None
    acquired: list[bool] = []

    def check_locks() -> None:
        for lock in (limiter._lock, bucket_lock):
            available = lock.acquire(timeout=0.1)
            acquired.append(available)
            if available:
                lock.release()

    checker = threading.Thread(target=check_locks, daemon=True)
    checker.start()
    checker.join(60)
    assert not checker.is_alive()
    return acquired[0], acquired[1]


class _FaultConnection(sqlite3.Connection):
    fail_rollback = False
    fail_timeout_restore = False
    timeout_was_set = False

    def rollback(self) -> None:
        if self.fail_rollback:
            raise RuntimeError("injected rollback failure")
        super().rollback()

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        if sql.startswith("PRAGMA busy_timeout = "):
            if self.timeout_was_set and self.fail_timeout_restore:
                raise RuntimeError("injected timeout restoration failure")
            self.timeout_was_set = True
        return super().execute(sql, *args, **kwargs)


@pytest.mark.timing_sensitive
@pytest.mark.parametrize("timeout", [None, 5.0])
def test_blocked_acquire_wakes_on_shutdown(timeout: float | None) -> None:
    from elspeth.core.rate_limit import RateLimiter

    waiting = threading.Event()

    class Shutdown(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            waiting.set()
            return super().wait(timeout)

    shutdown = Shutdown()
    failures: list[Exception] = []
    with RateLimiter("shutdown", requests_per_minute=1, window_ms=30_000) as limiter:
        limiter.acquire()

        def acquire() -> None:
            try:
                limiter.acquire(timeout=timeout, shutdown_event=shutdown)
            except Exception as exc:
                failures.append(exc)

        worker = threading.Thread(target=acquire)
        worker.start()
        try:
            assert waiting.wait(60), "waiter never reached a full bucket"
            shutdown.set()
            worker.join(5)
            assert not worker.is_alive()
            [error] = failures
            assert type(error) is InterruptedError
        finally:
            shutdown.set()
            worker.join()


class TestRateLimiterValidation:
    """Tests for rate limiter input validation."""

    def test_rejects_empty_name(self) -> None:
        """Empty name is rejected."""
        from elspeth.core.rate_limit import RateLimiter

        with pytest.raises(ValueError, match="Invalid rate limiter name"):
            RateLimiter(name="", requests_per_minute=60)

    def test_rejects_name_starting_with_number(self) -> None:
        """Name starting with number is rejected."""
        from elspeth.core.rate_limit import RateLimiter

        with pytest.raises(ValueError, match="Invalid rate limiter name"):
            RateLimiter(name="123api", requests_per_minute=60)

    def test_rejects_name_with_special_characters(self) -> None:
        """Name with special characters is rejected."""
        from elspeth.core.rate_limit import RateLimiter

        with pytest.raises(ValueError, match="Invalid rate limiter name"):
            RateLimiter(name="my-api", requests_per_minute=60)

        with pytest.raises(ValueError, match="Invalid rate limiter name"):
            RateLimiter(name="my.api", requests_per_minute=60)

        with pytest.raises(ValueError, match="Invalid rate limiter name"):
            RateLimiter(name="my api", requests_per_minute=60)

    def test_rejects_sql_injection_attempt(self) -> None:
        """SQL injection attempts in name are rejected."""
        from elspeth.core.rate_limit import RateLimiter

        with pytest.raises(ValueError, match="Invalid rate limiter name"):
            RateLimiter(name="api; DROP TABLE users;--", requests_per_minute=60)

    def test_accepts_valid_names(self) -> None:
        """Valid names are accepted."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="api", requests_per_minute=60) as limiter:
            assert limiter.name == "api"

        with RateLimiter(name="my_api", requests_per_minute=60) as limiter:
            assert limiter.name == "my_api"

        with RateLimiter(name="MyApi123", requests_per_minute=60) as limiter:
            assert limiter.name == "MyApi123"

        with RateLimiter(name="API_v2_production", requests_per_minute=60) as limiter:
            assert limiter.name == "API_v2_production"

    def test_rejects_zero_requests_per_minute(self) -> None:
        """Zero requests_per_minute is rejected."""
        from elspeth.core.rate_limit import RateLimiter

        with pytest.raises(ValueError, match="requests_per_minute must be positive"):
            RateLimiter(name="test", requests_per_minute=0)

    def test_rejects_negative_requests_per_minute(self) -> None:
        """Negative requests_per_minute is rejected."""
        from elspeth.core.rate_limit import RateLimiter

        with pytest.raises(ValueError, match="requests_per_minute must be positive"):
            RateLimiter(name="test", requests_per_minute=-5)

    def test_core_rate_limiter_does_not_import_engine_clock_contract(self) -> None:
        """Core rate limiting must depend on the neutral monotonic clock contract."""
        import elspeth.core.rate_limit.limiter as limiter_module

        source_path = Path(limiter_module.__file__)
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        imported_modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module is not None}

        assert "elspeth.engine.clock" not in imported_modules


class TestRateLimiter:
    """Tests for rate limiting wrapper."""

    def test_acquire_timeout_includes_lock_contention_and_refuses_late_grant(self) -> None:
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="contention", requests_per_minute=60) as limiter:
            held = threading.Event()
            release = threading.Event()

            def hold_lock() -> None:
                with limiter._lock:
                    held.set()
                    release.wait(30)

            holder = threading.Thread(target=hold_lock)
            holder.start()
            try:
                assert held.wait(60)
                started = time.monotonic()
                with pytest.raises(TimeoutError, match=r"within 0\.03s timeout"):
                    limiter.acquire(timeout=0.03)
                assert time.monotonic() - started < 5
            finally:
                release.set()
                holder.join()
            limiter.acquire(timeout=5)

    @pytest.mark.parametrize("elapsed", [1.0, 1.25])
    def test_acquire_keeps_grant_at_or_after_deadline(self, monkeypatch: pytest.MonkeyPatch, elapsed: float) -> None:
        from elspeth.core.rate_limit import RateLimiter
        from elspeth.engine.clock import MockClock

        clock = MockClock()
        with RateLimiter(name="slow_bucket", requests_per_minute=1, clock=clock, sleep=clock.sleep) as limiter:
            original = limiter._limiter.try_acquire

            def slow_grant(name: str, *, weight: int) -> bool:
                granted = bool(original(name, weight=weight))
                clock.advance(elapsed)
                return granted

            monkeypatch.setattr(limiter._limiter, "try_acquire", slow_grant)
            limiter.acquire(timeout=1.0)
            assert clock.monotonic() == elapsed
            assert not limiter.try_acquire()

    @pytest.mark.timing_sensitive
    def test_persistent_acquire_bounds_sqlite_lock_wait(self, tmp_path: Path) -> None:
        from elspeth.core.rate_limit import RateLimiter

        db_path = tmp_path / "contended.db"
        with (
            long_sqlite_wait(),
            RateLimiter(name="sqlite_deadline", requests_per_minute=60, persistence_path=str(db_path)) as limiter,
            sqlite3.connect(db_path) as blocker,
        ):
            blocker.execute("BEGIN EXCLUSIVE")
            start = time.monotonic()
            with pytest.raises(TimeoutError, match="within"):
                limiter.acquire(timeout=0.05)
            assert time.monotonic() - start < 5

    @pytest.mark.timing_sensitive
    def test_persistent_commit_refusal_releases_write_transaction(self, tmp_path: Path) -> None:
        from elspeth.core.rate_limit import RateLimiter

        db_path = tmp_path / "commit_contended.db"
        with (
            long_sqlite_wait(),
            RateLimiter(name="commit_deadline", requests_per_minute=60, persistence_path=str(db_path)) as limiter,
            sqlite3.connect(db_path) as reader,
            sqlite3.connect(db_path, timeout=0.1) as writer,
        ):
            conn = limiter._conn
            assert conn is not None
            original_busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            bucket_lock = limiter._sqlite_bucket_lock
            assert bucket_lock is not None
            with bucket_lock:
                reader.execute("BEGIN")
                reader.execute("SELECT COUNT(*) FROM ratelimit_commit_deadline").fetchone()
                sends = 0
                started = time.monotonic()
                try:
                    with pytest.raises(TimeoutError, match="within"):
                        limiter.acquire(timeout=0.05)
                        sends += 1
                    assert time.monotonic() - started < 5
                finally:
                    reader.rollback()
                assert sends == 0
                assert conn.in_transaction is False
                assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == original_busy_timeout
                writer.execute("INSERT INTO ratelimit_commit_deadline (name, item_timestamp) VALUES ('other', 0)")
                writer.commit()

    @pytest.mark.parametrize("error", [RuntimeError, SystemExit, sqlite3.OperationalError])
    def test_persistent_acquire_exception_unwinds_transaction_and_restores_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
    ) -> None:
        from elspeth.core.rate_limit import RateLimiter

        db_path = tmp_path / "exception.db"
        with RateLimiter(name="exception", requests_per_minute=60, persistence_path=str(db_path)) as limiter:
            conn = limiter._conn
            assert conn is not None
            original_busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]

            def fail_after_insert(*_args: object, **_kwargs: object) -> bool:
                conn.execute("INSERT INTO ratelimit_exception (name, item_timestamp) VALUES ('partial', 0)")
                if error is sqlite3.OperationalError:
                    conn.execute("SELECT * FROM missing_bucket_table")
                raise error("injected")

            monkeypatch.setattr(limiter._limiter, "try_acquire", fail_after_insert)
            with pytest.raises(error):
                # Even an unbounded caller temporarily caps each SQLite wait.
                limiter.acquire()
            assert conn.in_transaction is False
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == original_busy_timeout
            assert _locks_available_from_another_thread(limiter) == (True, True)

    @pytest.mark.parametrize("failure", ["rollback", "timeout_restore"])
    def test_persistent_acquire_cleanup_failure_releases_locks(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
        from elspeth.core.rate_limit import RateLimiter

        original_connect = sqlite3.connect

        def connect_with_fault(database: str | Path, *, check_same_thread: bool = True) -> _FaultConnection:
            return original_connect(database, check_same_thread=check_same_thread, factory=_FaultConnection)

        monkeypatch.setattr(sqlite3, "connect", connect_with_fault)
        with RateLimiter(name="cleanup_fault", requests_per_minute=60, persistence_path=str(tmp_path / "cleanup.db")) as limiter:
            conn = limiter._conn
            assert isinstance(conn, _FaultConnection)
            original_busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]

            if failure == "rollback":

                def fail_after_insert(*_args: object, **_kwargs: object) -> bool:
                    conn.execute("INSERT INTO ratelimit_cleanup_fault (name, item_timestamp) VALUES ('partial', 0)")
                    raise ValueError("injected write failure")

                monkeypatch.setattr(limiter._limiter, "try_acquire", fail_after_insert)
                conn.fail_rollback = True
                expected = "injected rollback failure"
            else:
                conn.fail_timeout_restore = True
                expected = "injected timeout restoration failure"

            with pytest.raises(RuntimeError, match=expected):
                limiter.acquire()
            assert _locks_available_from_another_thread(limiter) == (True, True)
            if failure == "rollback":
                if conn.in_transaction:
                    sqlite3.Connection.rollback(conn)
            else:
                assert conn.in_transaction is False
            current_busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            if failure == "rollback":
                assert current_busy_timeout == original_busy_timeout
            else:
                assert current_busy_timeout != original_busy_timeout

    def test_persistent_acquire_success_restores_timeout(self, tmp_path: Path) -> None:
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="successful", requests_per_minute=60, persistence_path=str(tmp_path / "success.db")) as limiter:
            conn = limiter._conn
            assert conn is not None
            original_busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            limiter.acquire()
            assert conn.in_transaction is False
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == original_busy_timeout

    @pytest.mark.parametrize("operation", ["try_acquire", "leak", "flush"])
    def test_other_bucket_write_failures_unwind_transaction(self, tmp_path: Path, operation: str) -> None:
        from elspeth.core.rate_limit import RateLimiter

        db_path = tmp_path / "bucket_write.db"
        with (
            RateLimiter(name="bucket_write", requests_per_minute=60, persistence_path=str(db_path)) as limiter,
            sqlite3.connect(db_path) as reader,
            sqlite3.connect(db_path, timeout=0.1) as writer,
        ):
            conn = limiter._conn
            assert conn is not None
            if operation != "try_acquire":
                limiter.acquire(timeout=1)
            conn.execute("PRAGMA busy_timeout = 25")
            bucket_lock = limiter._sqlite_bucket_lock
            assert bucket_lock is not None
            with bucket_lock:
                reader.execute("BEGIN")
                reader.execute("SELECT COUNT(*) FROM ratelimit_bucket_write").fetchone()
                try:
                    if operation == "try_acquire":
                        assert not limiter.try_acquire()
                    elif operation == "leak":
                        assert limiter._bucket.leak(int(time.time() * 1000) + 100_000) == 0
                    else:
                        with pytest.raises(sqlite3.OperationalError) as caught:
                            limiter._bucket.flush()
                        assert caught.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
                finally:
                    reader.rollback()
            assert conn.in_transaction is False
            writer.execute("INSERT INTO ratelimit_bucket_write (name, item_timestamp) VALUES ('other', 0)")
            writer.commit()

    @pytest.mark.timing_sensitive
    def test_unbounded_acquire_waits_for_mutex_then_grants(self) -> None:
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="special_timeout", requests_per_minute=60) as limiter:
            held = threading.Event()
            release = threading.Event()

            def hold_lock() -> None:
                with limiter._lock:
                    held.set()
                    release.wait(1)

            holder = threading.Thread(target=hold_lock)
            holder.start()
            assert held.wait(1)
            timer = threading.Timer(0.05, release.set)
            timer.start()
            try:
                started = time.monotonic()
                limiter.acquire()
                assert time.monotonic() - started >= 0.04
            finally:
                release.set()
                holder.join(1)
                timer.join(1)

    def test_create_limiter(self) -> None:
        """Can create a rate limiter."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(
            name="test_api",
            requests_per_minute=60,
        ) as limiter:
            assert limiter.name == "test_api"

    def test_acquire_within_limit(self) -> None:
        """acquire() succeeds without any wait when under limit."""
        from elspeth.core.rate_limit import RateLimiter
        from elspeth.engine.clock import MockClock

        clock = MockClock()
        with RateLimiter(name="test", requests_per_minute=600, clock=clock, sleep=clock.sleep) as limiter:
            limiter.acquire()
            assert clock.monotonic() == 0

    def test_try_acquire_returns_false_when_exceeded(self) -> None:
        """try_acquire() returns False instead of blocking."""
        from elspeth.core.rate_limit import RateLimiter

        # Only 1 request per minute
        with RateLimiter(name="test", requests_per_minute=1) as limiter:
            # First: succeeds
            assert limiter.try_acquire() is True

            # Second (immediate): should fail without blocking
            assert limiter.try_acquire() is False

    def test_underlying_limiter_stays_in_wrapper_nonblocking_mode(self) -> None:
        """Wrapper polling should not mutate pyrate-limiter mode per acquire."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="nonblocking_mode", requests_per_minute=1) as limiter:
            assert limiter._limiter.max_delay is None
            assert limiter._limiter.raise_when_fail is False

            assert limiter.try_acquire() is True
            assert limiter._limiter.max_delay is None
            assert limiter._limiter.raise_when_fail is False

            assert limiter.try_acquire() is False
            assert limiter._limiter.max_delay is None
            assert limiter._limiter.raise_when_fail is False

    def test_limiter_with_sqlite_persistence(self, tmp_path: Path) -> None:
        """Rate limits persist across limiter instances."""
        from elspeth.core.rate_limit import RateLimiter

        db_path = tmp_path / "limits.db"

        # First limiter uses up the quota
        limiter1 = RateLimiter(
            name="persistent",
            requests_per_minute=1,
            persistence_path=str(db_path),
        )
        limiter1.acquire()
        limiter1.close()  # Clean up first limiter

        # Second limiter (same name, same db) should see used quota
        limiter2 = RateLimiter(
            name="persistent",
            requests_per_minute=1,
            persistence_path=str(db_path),
        )

        # Should fail because quota already used
        assert limiter2.try_acquire() is False
        limiter2.close()

    def test_limiter_creates_persistence_parent_directory(self, tmp_path: Path) -> None:
        """Nested SQLite persistence paths create their parent directory."""
        from elspeth.core.rate_limit import RateLimiter

        db_path = tmp_path / "rate_limit" / "limits.db"

        with RateLimiter(
            name="persistent",
            requests_per_minute=60,
            persistence_path=str(db_path),
        ):
            pass

        assert db_path.exists()

    def test_limiter_context_manager(self) -> None:
        """RateLimiter can be used as context manager."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="ctx_test", requests_per_minute=60) as limiter:
            limiter.acquire()
            assert limiter.try_acquire() is True

    def test_weight_parameter(self) -> None:
        """acquire() respects weight parameter."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="weighted", requests_per_minute=5) as limiter:
            # Use up all 5 tokens at once
            limiter.acquire(weight=5)

            # Should fail - all tokens used
            assert limiter.try_acquire(weight=1) is False

    def test_requests_per_minute_limit(self) -> None:
        """Per-minute rate limits are enforced."""
        from elspeth.core.rate_limit import RateLimiter

        # Only 3 requests per minute
        with RateLimiter(
            name="minute_limit",
            requests_per_minute=3,
        ) as limiter:
            # First three should work
            assert limiter.try_acquire() is True
            assert limiter.try_acquire() is True
            assert limiter.try_acquire() is True

            # Fourth should fail (hit minute limit)
            assert limiter.try_acquire() is False


class TestRateLimitRegistry:
    """Tests for rate limiter registry."""

    def test_get_or_create_limiter(self) -> None:
        from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
        from elspeth.core.config import RateLimitSettings
        from elspeth.core.rate_limit import RateLimitRegistry

        settings = RateLimitSettings(default_requests_per_minute=60)
        config = RuntimeRateLimitConfig.from_settings(settings)
        registry = RateLimitRegistry(config)

        limiter1 = registry.get_limiter("api_a")
        limiter2 = registry.get_limiter("api_a")

        # Same instance returned
        assert limiter1 is limiter2

    def test_different_services_different_limiters(self) -> None:
        from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
        from elspeth.core.config import RateLimitSettings
        from elspeth.core.rate_limit import RateLimitRegistry

        settings = RateLimitSettings(default_requests_per_minute=60)
        config = RuntimeRateLimitConfig.from_settings(settings)
        registry = RateLimitRegistry(config)

        limiter_a = registry.get_limiter("api_a")
        limiter_b = registry.get_limiter("api_b")

        assert limiter_a is not limiter_b

    def test_registry_respects_service_config(self) -> None:
        from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
        from elspeth.core.config import RateLimitSettings, ServiceRateLimit
        from elspeth.core.rate_limit import RateLimiter, RateLimitRegistry

        settings = RateLimitSettings(
            default_requests_per_minute=60,
            services={
                "slow_api": ServiceRateLimit(requests_per_minute=10),
            },
        )
        config = RuntimeRateLimitConfig.from_settings(settings)
        registry = RateLimitRegistry(config)

        default_limiter = registry.get_limiter("fast_api")
        slow_limiter = registry.get_limiter("slow_api")

        # Type narrowing: enabled registry returns RateLimiter, not NoOpLimiter
        assert isinstance(default_limiter, RateLimiter)
        assert isinstance(slow_limiter, RateLimiter)
        assert default_limiter._requests_per_minute == 60
        assert slow_limiter._requests_per_minute == 10

    def test_registry_disabled(self) -> None:
        from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
        from elspeth.core.config import RateLimitSettings
        from elspeth.core.rate_limit import NoOpLimiter, RateLimitRegistry

        settings = RateLimitSettings(enabled=False)
        config = RuntimeRateLimitConfig.from_settings(settings)
        registry = RateLimitRegistry(config)

        limiter = registry.get_limiter("any_api")

        # Should return no-op limiter
        assert isinstance(limiter, NoOpLimiter)

    def test_registry_disabled_returns_same_noop_instance(self) -> None:
        """When disabled, registry returns the same NoOpLimiter instance."""
        from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
        from elspeth.core.config import RateLimitSettings
        from elspeth.core.rate_limit import NoOpLimiter, RateLimitRegistry

        settings = RateLimitSettings(enabled=False)
        config = RuntimeRateLimitConfig.from_settings(settings)
        registry = RateLimitRegistry(config)

        limiter1 = registry.get_limiter("api_a")
        limiter2 = registry.get_limiter("api_b")

        # Should return the same cached instance
        assert isinstance(limiter1, NoOpLimiter)
        assert limiter1 is limiter2

    def test_close_clears_registry(self) -> None:
        """close() clears all limiters from the registry."""
        from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
        from elspeth.core.config import RateLimitSettings
        from elspeth.core.rate_limit import RateLimitRegistry

        settings = RateLimitSettings(default_requests_per_minute=60)
        config = RuntimeRateLimitConfig.from_settings(settings)
        registry = RateLimitRegistry(config)

        # Create some limiters
        limiter_a = registry.get_limiter("api_a")
        limiter_b = registry.get_limiter("api_b")

        # Verify they exist
        assert limiter_a is registry.get_limiter("api_a")
        assert limiter_b is registry.get_limiter("api_b")

        # Close all
        registry.close()

        # New calls should create new instances
        new_limiter_a = registry.get_limiter("api_a")
        new_limiter_b = registry.get_limiter("api_b")

        assert new_limiter_a is not limiter_a
        assert new_limiter_b is not limiter_b

    def test_registry_close(self) -> None:
        """close() cleans up all limiters."""
        from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
        from elspeth.core.config import RateLimitSettings
        from elspeth.core.rate_limit import RateLimitRegistry

        settings = RateLimitSettings(default_requests_per_minute=60)
        config = RuntimeRateLimitConfig.from_settings(settings)
        registry = RateLimitRegistry(config)

        # Create some limiters
        registry.get_limiter("api_a")
        registry.get_limiter("api_b")

        # Close should not raise
        registry.close()

        # After close, registry should be empty (new calls create new instances)
        # This verifies close() cleared internal state
        assert len(registry._limiters) == 0


class TestNoOpLimiter:
    """Tests for NoOpLimiter."""

    def test_noop_limiter_acquire(self) -> None:
        """NoOpLimiter.acquire() always succeeds instantly and returns None."""
        from elspeth.core.rate_limit import NoOpLimiter

        limiter = NoOpLimiter()

        # Should not block or raise, and should return None
        limiter.acquire()
        limiter.acquire(weight=100)
        # No assertion needed - acquire() returns None by design

    def test_noop_limiter_try_acquire(self) -> None:
        """NoOpLimiter.try_acquire() always returns True."""
        from elspeth.core.rate_limit import NoOpLimiter

        limiter = NoOpLimiter()

        assert limiter.try_acquire() is True
        assert limiter.try_acquire(weight=100) is True

    def test_noop_limiter_context_manager(self) -> None:
        """NoOpLimiter can be used as a context manager."""
        from elspeth.core.rate_limit import NoOpLimiter

        with NoOpLimiter() as limiter:
            limiter.acquire()
            assert limiter.try_acquire() is True

    def test_noop_limiter_close(self) -> None:
        """NoOpLimiter.close() returns None and is idempotent."""
        from elspeth.core.rate_limit import NoOpLimiter

        limiter = NoOpLimiter()

        # Should not raise - close() returns None by design
        limiter.close()

        # Should be idempotent (calling twice doesn't raise)
        limiter.close()
        # No assertion needed - close() returns None by design


class TestExcepthookSuppression:
    """Tests for the narrowly-scoped thread exception suppression.

    The rate limiter installs a custom threading.excepthook to suppress
    benign AssertionError from pyrate-limiter's leaker thread cleanup.
    These tests verify suppression is narrowly scoped.
    """

    def test_suppression_only_for_registered_threads(self) -> None:
        """Unregistered threads should not be suppressed."""

        from elspeth.core.rate_limit.limiter import (
            _custom_excepthook,
            _suppressed_lock,
            _suppressed_thread_idents,
        )

        # Create a mock ExceptHookArgs for an unregistered thread
        class MockThread:
            ident = 99999  # Not in suppression set
            name = "unregistered_thread"

        class MockArgs:
            exc_type = AssertionError
            exc_value = AssertionError("test")
            exc_traceback = None
            thread = MockThread()

        # Ensure the thread is NOT in the suppression set
        with _suppressed_lock:
            _suppressed_thread_idents.discard(99999)

        # Track if original hook was called
        original_called = []
        import elspeth.core.rate_limit.limiter as limiter_module

        original_hook = limiter_module._original_excepthook
        limiter_module._original_excepthook = lambda args: original_called.append(True)

        try:
            _custom_excepthook(MockArgs())  # type: ignore[arg-type]
            # Original hook should have been called
            assert len(original_called) == 1
        finally:
            limiter_module._original_excepthook = original_hook

    def test_suppression_only_for_assertion_error(self) -> None:
        """Only AssertionError should be suppressed, not other exceptions."""

        from elspeth.core.rate_limit.limiter import (
            _custom_excepthook,
            _suppressed_lock,
            _suppressed_thread_idents,
        )

        class MockThread:
            ident = 88888
            name = "registered_thread"

        # Register the thread for suppression
        with _suppressed_lock:
            _suppressed_thread_idents.add(88888)

        try:
            # Test with ValueError - should NOT be suppressed
            class MockArgsValueError:
                exc_type = ValueError  # Not AssertionError
                exc_value = ValueError("test")
                exc_traceback = None
                thread = MockThread()

            original_called = []
            import elspeth.core.rate_limit.limiter as limiter_module

            original_hook = limiter_module._original_excepthook
            limiter_module._original_excepthook = lambda args: original_called.append(True)

            try:
                _custom_excepthook(MockArgsValueError())  # type: ignore[arg-type]
                # Original hook should have been called (not suppressed)
                assert len(original_called) == 1
            finally:
                limiter_module._original_excepthook = original_hook
        finally:
            with _suppressed_lock:
                _suppressed_thread_idents.discard(88888)

    def test_suppression_works_for_registered_assertion_error(self) -> None:
        """Registered thread + AssertionError should be suppressed."""

        from elspeth.core.rate_limit.limiter import (
            _custom_excepthook,
            _suppressed_lock,
            _suppressed_thread_idents,
        )

        class MockThread:
            ident = 77777
            name = "leaker_thread"

        # Register the thread for suppression
        with _suppressed_lock:
            _suppressed_thread_idents.add(77777)

        class MockArgs:
            exc_type = AssertionError
            exc_value = AssertionError("bucket disposed")
            exc_traceback = None
            thread = MockThread()

        original_called = []
        import elspeth.core.rate_limit.limiter as limiter_module

        original_hook = limiter_module._original_excepthook
        limiter_module._original_excepthook = lambda args: original_called.append(True)

        try:
            _custom_excepthook(MockArgs())  # type: ignore[arg-type]
            # Original hook should NOT have been called (suppressed)
            assert len(original_called) == 0

            # Thread should be removed from suppression set after suppression
            with _suppressed_lock:
                assert 77777 not in _suppressed_thread_idents
        finally:
            limiter_module._original_excepthook = original_hook
            # Cleanup just in case
            with _suppressed_lock:
                _suppressed_thread_idents.discard(77777)

    def test_hook_not_installed_when_no_suppressions_pending(self) -> None:
        """The custom excepthook is NOT installed when no suppressions are pending.

        Regression test for elspeth-rapid-16yh: the module previously replaced
        threading.excepthook at import time, affecting all threads globally.
        Now the hook is only installed during close() and restored after.
        """
        import elspeth.core.rate_limit.limiter as limiter_module

        # With no pending suppressions, the hook must not be installed
        assert not limiter_module._hook_installed
        assert threading.excepthook is not limiter_module._custom_excepthook

    def test_hook_lifecycle_install_and_restore(self) -> None:
        """Hook is installed during close() and restored to original after."""
        import elspeth.core.rate_limit.limiter as limiter_module
        from elspeth.core.rate_limit import RateLimiter

        saved_hook = threading.excepthook

        limiter = RateLimiter(name="hook_lifecycle", requests_per_minute=60)
        limiter.acquire()
        limiter.close()

        # After close completes, hook should be restored
        assert not limiter_module._hook_installed
        assert threading.excepthook is saved_hook

    def test_suppression_cleanup_after_clean_exit(self) -> None:
        """Thread idents are cleaned up even when thread exits without exception.

        Verifies fix for stale thread ident accumulation. After close(),
        leaker thread idents should be removed from the suppression set
        regardless of whether AssertionError was raised.
        """
        from elspeth.core.rate_limit import RateLimiter
        from elspeth.core.rate_limit.limiter import (
            _suppressed_lock,
            _suppressed_thread_idents,
        )

        # Create rate limiter which spawns a leaker thread
        limiter = RateLimiter(name="cleanup_test", requests_per_minute=60)

        # Acquire to ensure leaker thread is active
        limiter.acquire()

        # Get leaker ident before close. pyrate-limiter declares _leaker as a
        # class-level attribute (Optional[Leaker] = None), so it is always
        # present on the pinned version — access it directly, matching the
        # production close() path.
        leaker = limiter._limiter.bucket_factory._leaker
        leaker_ident = leaker.ident if leaker is not None else None

        # Close the limiter - this should clean up thread idents
        limiter.close()

        # Verify leaker ident was removed from suppression set (if it was registered)
        if leaker_ident is not None:
            with _suppressed_lock:
                assert leaker_ident not in _suppressed_thread_idents, (
                    f"Stale thread ident {leaker_ident} found in suppression set after close()"
                )


class TestAcquireThreadSafety:
    """Tests for acquire() thread safety."""

    def test_acquire_concurrency_no_interleaving(self) -> None:
        """Multiple threads calling acquire() should not interleave incorrectly.

        Verifies that concurrent acquire() calls are thread-safe and that
        tokens are consumed correctly without race conditions.
        """
        import threading

        from elspeth.core.rate_limit import RateLimiter

        # Allow 10 requests per minute (enough for this test)
        with RateLimiter(name="concurrent_test", requests_per_minute=10) as limiter:
            results: list[bool] = []
            errors: list[Exception] = []

            def worker() -> None:
                try:
                    # Each thread tries to acquire 1 token
                    limiter.acquire(weight=1)
                    results.append(True)
                except Exception as e:
                    errors.append(e)

            # Launch 10 threads (exactly at limit)
            threads = [threading.Thread(target=worker) for _ in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            # All 10 should succeed (no errors)
            assert len(errors) == 0, f"Unexpected errors: {errors}"
            assert len(results) == 10

            # The 11th acquire should fail (quota exhausted)
            assert limiter.try_acquire() is False

    def test_acquire_timeout_parameter(self) -> None:
        """acquire() should respect timeout parameter and raise TimeoutError.

        Verifies that acquire() doesn't block forever when rate limited.
        Critical for high-stakes audit systems that require bounded behavior.
        """
        import pytest

        from elspeth.core.rate_limit import RateLimiter

        # Very restrictive: 1 request per minute
        with RateLimiter(name="timeout_test", requests_per_minute=1) as limiter:
            # First request: succeeds
            limiter.acquire()

            # Second request with short timeout: should raise TimeoutError
            with pytest.raises(TimeoutError, match=r"Failed to acquire.*timeout"):
                limiter.acquire(weight=1, timeout=0.1)

    def test_acquire_with_timeout_none_accepts_parameter(self) -> None:
        """acquire() accepts timeout=None parameter (API compatibility test).

        This test verifies that timeout=None doesn't raise an exception.
        We don't test actual indefinite blocking behavior as that would
        make the test suite hang - the other tests verify timeout behavior.
        """
        from elspeth.core.rate_limit import RateLimiter

        # Create limiter with capacity
        with RateLimiter(name="timeout_none_test", requests_per_minute=60) as limiter:
            # Should not raise - verifies timeout=None is accepted
            limiter.acquire(weight=1, timeout=None)

            # Should also work without explicit timeout parameter
            limiter.acquire(weight=1)


class TestAcquireTimeoutValidation:
    """Regression: acquire() must reject NaN/Infinity/negative timeouts.

    NaN timeout causes infinite hang because NaN comparison always returns False,
    so `remaining <= 0` never triggers and the loop never exits.
    """

    def test_nan_timeout_raises_value_error(self) -> None:
        """NaN timeout raises ValueError instead of hanging forever."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="nan_test", requests_per_minute=60) as limiter, pytest.raises(ValueError, match="finite"):
            limiter.acquire(timeout=float("nan"))

    def test_infinity_timeout_raises_value_error(self) -> None:
        """Infinity timeout raises ValueError."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="inf_test", requests_per_minute=60) as limiter, pytest.raises(ValueError, match="finite"):
            limiter.acquire(timeout=float("inf"))

    def test_negative_infinity_timeout_raises_value_error(self) -> None:
        """Negative Infinity timeout raises ValueError."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="neginf_test", requests_per_minute=60) as limiter, pytest.raises(ValueError, match="finite"):
            limiter.acquire(timeout=float("-inf"))

    def test_negative_timeout_raises_value_error(self) -> None:
        """Negative timeout raises ValueError."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="neg_test", requests_per_minute=60) as limiter, pytest.raises(ValueError, match="non-negative"):
            limiter.acquire(timeout=-1.0)

    def test_zero_timeout_accepted(self) -> None:
        """Zero timeout is valid (means try once, fail immediately if blocked)."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="zero_test", requests_per_minute=60) as limiter:
            # Should succeed (capacity available)
            limiter.acquire(timeout=0.0)

    def test_positive_finite_timeout_accepted(self) -> None:
        """Normal positive timeout still works."""
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="pos_test", requests_per_minute=60) as limiter:
            limiter.acquire(timeout=1.0)


class TestRateLimiterWeightValidation:
    """Weight parameter must be validated before reaching pyrate-limiter."""

    @pytest.mark.parametrize("bad_weight", [0, -1, -100], ids=["zero", "neg1", "neg100"])
    def test_acquire_rejects_non_positive_weight(self, bad_weight: int) -> None:
        from elspeth.core.rate_limit import RateLimiter

        with (
            RateLimiter(name="wv_test", requests_per_minute=60) as limiter,
            pytest.raises(ValueError, match="weight must be positive"),
        ):
            limiter.acquire(weight=bad_weight)

    @pytest.mark.parametrize("bad_weight", [0, -1], ids=["zero", "neg1"])
    def test_try_acquire_rejects_non_positive_weight(self, bad_weight: int) -> None:
        from elspeth.core.rate_limit import RateLimiter

        with (
            RateLimiter(name="wv_try_test", requests_per_minute=60) as limiter,
            pytest.raises(ValueError, match="weight must be positive"),
        ):
            limiter.try_acquire(weight=bad_weight)

    def test_acquire_rejects_bool_weight(self) -> None:
        from elspeth.core.rate_limit import RateLimiter

        with (
            RateLimiter(name="wv_bool_test", requests_per_minute=60) as limiter,
            pytest.raises(TypeError, match="weight must be int"),
        ):
            limiter.acquire(weight=True)

    def test_valid_weight_accepted(self) -> None:
        from elspeth.core.rate_limit import RateLimiter

        with RateLimiter(name="wv_ok_test", requests_per_minute=60) as limiter:
            limiter.acquire(weight=1)
            limiter.acquire(weight=5)


class TestRateLimiterLifecycleGuard:
    """RateLimiter must reject calls after close()."""

    def test_acquire_after_close_raises(self) -> None:
        from elspeth.core.rate_limit import RateLimiter

        limiter = RateLimiter(name="lc_acq_test", requests_per_minute=60)
        limiter.close()
        with pytest.raises(RuntimeError, match="has been closed"):
            limiter.acquire()

    def test_try_acquire_after_close_raises(self) -> None:
        from elspeth.core.rate_limit import RateLimiter

        limiter = RateLimiter(name="lc_try_test", requests_per_minute=60)
        limiter.close()
        with pytest.raises(RuntimeError, match="has been closed"):
            limiter.try_acquire()

    def test_double_close_is_harmless(self) -> None:
        from elspeth.core.rate_limit import RateLimiter

        limiter = RateLimiter(name="lc_dbl_test", requests_per_minute=60)
        limiter.close()
        limiter.close()  # Should not raise


def test_a_wait_for_a_grant_renews_the_claim_of_its_own_thread() -> None:
    """The first in line and the ones behind it renew; a worker thread, which holds no claim, does not."""
    from elspeth.core.rate_limit import RateLimiter

    renewed: list[int] = []

    def acquire() -> None:
        limiter.acquire()

    def acquire_with_a_claim() -> None:
        with renew_claim_during_limiter_waits(lambda: renewed.append(threading.get_ident())):
            limiter.acquire()

    with RateLimiter("renewing", requests_per_minute=1, window_ms=200) as limiter:
        limiter.acquire()
        threads = [threading.Thread(target=target) for target in (acquire, acquire_with_a_claim, acquire_with_a_claim)]
        with renew_claim_during_limiter_waits(lambda: renewed.append(-1)):
            for thread in threads:
                thread.start()
        idents = [thread.ident for thread in threads]
        for thread in threads:
            thread.join(60)
            assert not thread.is_alive()
    counts = Counter(renewed)
    assert set(counts) == set(idents[1:])
    assert min(counts.values()) > 1
