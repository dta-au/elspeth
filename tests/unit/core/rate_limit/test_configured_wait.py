"""The service policy governs admission even when clients pass no timeout."""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest

from elspeth.contracts.config.runtime import RuntimeRateLimitConfig
from elspeth.contracts.errors import LimiterWaitExceeded
from elspeth.core.config import RateLimitSettings, ServiceRateLimit
from elspeth.core.rate_limit import RateLimiter, RateLimitRegistry
from elspeth.engine.clock import MockClock


def _advance_waits(limiter: RateLimiter, clock: MockClock, monkeypatch: pytest.MonkeyPatch) -> Event:
    """Advance the budget clock on each poll and make capacity available at 61 seconds."""

    def sleep(delay: float) -> None:
        clock.advance(delay)
        if clock.monotonic() >= 61:
            limiter._bucket.flush()

    class Shutdown(Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout is not None
            sleep(timeout)
            return self.is_set()

    monkeypatch.setattr(limiter, "_clock", clock)
    monkeypatch.setattr(limiter, "_sleep", sleep)
    return Shutdown()


@pytest.mark.parametrize(("service", "cap"), [("api.example.com", 0.025), ("dynamic", 0.055)])
@pytest.mark.parametrize("bound", [False, True], ids=["registry", "run"])
def test_operator_cap_applies_without_client_timeout(service: str, cap: float, bound: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = RateLimitSettings(
        default_requests_per_minute=1,
        default_limiter_wait_seconds=0.055,
        services={"api.example.com": ServiceRateLimit(limiter_wait_seconds=0.025)},
    )
    registry = RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings))
    try:
        raw = registry.get_limiter(service)
        assert isinstance(raw, RateLimiter)
        clock = MockClock()
        shutdown = _advance_waits(raw, clock, monkeypatch)
        limiter = registry.for_run(shutdown).get_limiter(service) if bound else raw
        limiter.acquire()
        with pytest.raises(LimiterWaitExceeded) as refusal:
            limiter.acquire()

        assert refusal.value.service == service
        assert refusal.value.wait_budget_seconds == cap
        assert clock.monotonic() == pytest.approx(cap)
        assert not limiter.try_acquire()
        raw._bucket.flush()
        limiter.acquire()
    finally:
        registry.close()


def test_no_implicit_cap_across_a_full_window(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = RateLimitRegistry(RuntimeRateLimitConfig.from_settings(RateLimitSettings(default_requests_per_minute=1)))
    try:
        raw = registry.get_limiter("uncapped")
        assert isinstance(raw, RateLimiter)
        clock = MockClock()
        shutdown = _advance_waits(raw, clock, monkeypatch)
        limiter = registry.for_run(shutdown).get_limiter("uncapped")
        limiter.acquire()
        limiter.acquire()
        assert clock.monotonic() >= 61
        assert not limiter.try_acquire()
    finally:
        registry.close()


@pytest.mark.parametrize(("timeout", "error"), [(0.005, TimeoutError), (0.01, LimiterWaitExceeded), (0.2, LimiterWaitExceeded)])
def test_explicit_timeout_can_shorten_but_never_extend_operator_cap(
    timeout: float, error: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = RateLimitSettings(default_requests_per_minute=1, default_limiter_wait_seconds=0.01)
    registry = RateLimitRegistry(RuntimeRateLimitConfig.from_settings(settings))
    try:
        limiter = registry.get_limiter("api")
        assert isinstance(limiter, RateLimiter)
        clock = MockClock()
        _advance_waits(limiter, clock, monkeypatch)
        limiter.acquire()
        with pytest.raises(error):
            limiter.acquire(timeout=timeout)
        assert clock.monotonic() == min(timeout, 0.01)
    finally:
        registry.close()


def test_large_finite_wait_does_not_overflow_platform_lock() -> None:
    with RateLimiter("api", requests_per_minute=1) as limiter:
        limiter.acquire(timeout=1e100)
        assert not limiter.try_acquire()


def test_uncapped_sqlite_wait_retries_contention_without_a_run_event(tmp_path: Path) -> None:
    """A SQLite busy timeout must not become a hidden cap on blocking admission."""
    path = tmp_path / "shared.db"
    with closing(sqlite3.connect(path)) as blocker:

        def release_writer(_delay: float) -> None:
            assert blocker.in_transaction
            blocker.rollback()

        with RateLimiter("shared", 1, persistence_path=str(path), sleep=release_writer) as limiter:
            assert limiter._conn is not None and limiter._sqlite_bucket_lock is not None
            with limiter._sqlite_bucket_lock, blocker:
                limiter._conn.execute("PRAGMA busy_timeout = 1")
                blocker.execute("BEGIN EXCLUSIVE")
                limiter.acquire()
                assert not blocker.in_transaction
                assert not limiter.try_acquire()


@pytest.mark.parametrize("cancel", ["run", "batch"])
def test_bound_limiter_observes_both_shutdown_events_while_waiting(cancel: str, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = RateLimitRegistry(RuntimeRateLimitConfig.from_settings(RateLimitSettings(default_requests_per_minute=1)))
    run = Event()
    batch = Event()
    blocked = Event()
    try:
        raw = registry.get_limiter("pooled")
        assert isinstance(raw, RateLimiter)
        bound = registry.for_run(run).get_limiter("pooled")
        bound.acquire()
        original = raw._limiter.try_acquire

        def observe(name: str, *, weight: int) -> bool:
            granted = bool(original(name, weight=weight))
            if not granted:
                blocked.set()
            return granted

        monkeypatch.setattr(raw._limiter, "try_acquire", observe)
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiter = pool.submit(bound.acquire, shutdown_event=batch)
            try:
                assert blocked.wait(60)
                with raw._lock:
                    (run if cancel == "run" else batch).set()
                    raw._bucket.flush()
                with pytest.raises(InterruptedError):
                    waiter.result(timeout=60)
                assert run.is_set() is (cancel == "run")
                assert batch.is_set() is (cancel == "batch")
                next_worker = bound if cancel == "batch" else registry.for_run(Event()).get_limiter("pooled")
                next_worker.acquire(timeout=0, shutdown_event=Event())
            finally:
                run.set()
                batch.set()
    finally:
        registry.close()


@pytest.mark.parametrize("timeout", [None, 0.0])
def test_shutdown_during_grant_stops_dispatch_even_when_quota_was_spent(timeout: float | None, monkeypatch: pytest.MonkeyPatch) -> None:
    shutdown = Event()
    with RateLimiter("pooled", 1) as limiter:
        original = limiter._limiter.try_acquire

        def grant_then_cancel(name: str, *, weight: int) -> bool:
            granted = bool(original(name, weight=weight))
            shutdown.set()
            return granted

        monkeypatch.setattr(limiter._limiter, "try_acquire", grant_then_cancel)
        with pytest.raises(InterruptedError):
            limiter.acquire(timeout=timeout, shutdown_event=shutdown)
        assert not limiter.try_acquire()


def test_persistent_connections_share_the_last_token(tmp_path: Path) -> None:
    """Start the peer after the first count and before the first insert."""
    path = str(tmp_path / "quota.db")
    with RateLimiter("shared", 1, path) as first, RateLimiter("shared", 1, path, limiter_wait_seconds=0.05) as peer:
        assert first._conn is not None and first._sqlite_bucket_lock is not None and peer._sqlite_bucket_lock is not None
        peer_outcomes: list[str] = []

        def race(statement: str) -> None:
            if statement.lstrip().startswith("INSERT"):
                try:
                    peer.acquire(timeout=1)
                except LimiterWaitExceeded:
                    peer_outcomes.append("refused")
                else:
                    peer_outcomes.append("granted")

        with first._sqlite_bucket_lock, peer._sqlite_bucket_lock:
            first._conn.set_trace_callback(race)
            try:
                first.acquire()
            finally:
                first._conn.set_trace_callback(None)
            assert peer_outcomes == ["refused"]
            assert first._bucket.count() == 1
            assert not peer.try_acquire()
            assert peer._conn is not None and not peer._conn.in_transaction


def test_persistent_connections_do_not_expire_the_same_token_twice(tmp_path: Path) -> None:
    """The count of old tokens and their removal must share a transaction."""
    path = str(tmp_path / "quota.db")
    with RateLimiter("shared", 1, path) as first, RateLimiter("shared", 1, path) as peer:
        assert first._conn is not None and first._sqlite_bucket_lock is not None
        assert peer._conn is not None and peer._sqlite_bucket_lock is not None
        now = int(time.time() * 1000)
        peer_outcomes: list[int] = []

        def race(statement: str) -> None:
            if statement.lstrip().startswith("DELETE"):
                peer_outcomes.append(peer._bucket.leak(now))

        with first._sqlite_bucket_lock, peer._sqlite_bucket_lock:
            first.acquire()
            first._conn.execute("INSERT INTO ratelimit_shared (name, item_timestamp) VALUES ('shared', 0)")
            first._conn.commit()
            peer._conn.execute("PRAGMA busy_timeout = 0")
            first._conn.set_trace_callback(race)
            try:
                expired = first._bucket.leak(now)
            finally:
                first._conn.set_trace_callback(None)
            assert expired == 1
            assert peer_outcomes == [0]
            assert not peer.try_acquire()


@pytest.mark.parametrize("held", ["writer", "reader"])
def test_busy_cleanup_skips_one_cycle_then_expires_only_old_tokens(tmp_path: Path, held: str) -> None:
    path = str(tmp_path / "cleanup.db")
    with RateLimiter("shared", 1, path) as limiter, closing(sqlite3.connect(path)) as blocker:
        assert limiter._conn is not None and limiter._sqlite_bucket_lock is not None
        with limiter._sqlite_bucket_lock:
            limiter._conn.execute("PRAGMA busy_timeout = 0")
            limiter._conn.execute("INSERT INTO ratelimit_shared VALUES ('shared', 0), ('shared', 120000)")
            limiter._conn.commit()
            with blocker:
                # A writer blocks BEGIN IMMEDIATE. A reader blocks the commit after DELETE.
                blocker.execute("BEGIN IMMEDIATE" if held == "writer" else "BEGIN")
                assert blocker.execute("SELECT COUNT(*) FROM ratelimit_shared").fetchone() == (2,)
                assert limiter._bucket.leak(120000) == 0
                assert not limiter._conn.in_transaction
                assert limiter._bucket.count() == 2
            assert limiter._bucket.leak(120000) == 1
            assert limiter._conn.execute("SELECT item_timestamp FROM ratelimit_shared").fetchall() == [(120000,)]


def test_cleanup_surfaces_non_busy_sqlite_errors(tmp_path: Path) -> None:
    with RateLimiter("shared", 1, str(tmp_path / "cleanup.db")) as limiter:
        assert limiter._conn is not None and limiter._sqlite_bucket_lock is not None
        with limiter._sqlite_bucket_lock:
            limiter._conn.execute("PRAGMA query_only = ON")
            try:
                with pytest.raises(sqlite3.OperationalError) as error:
                    limiter._bucket.leak(120000)
                assert error.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
            finally:
                limiter._conn.execute("PRAGMA query_only = OFF")


@pytest.mark.parametrize("operation", ["try", "zero"])
@pytest.mark.parametrize("held", ["mutex", "bucket", "database"])
def test_immediate_acquire_does_not_wait_for_contention(tmp_path: Path, held: str, operation: str) -> None:
    path = str(tmp_path / "contended.db")
    with RateLimiter("shared", 1, path) as limiter, closing(sqlite3.connect(path)) as blocker, ThreadPoolExecutor(max_workers=1) as pool:
        assert limiter._sqlite_bucket_lock is not None and limiter._conn is not None
        original_timeout = limiter._conn.execute("PRAGMA busy_timeout").fetchone()

        def attempt() -> None:
            if operation == "try":
                assert not limiter.try_acquire()
            else:
                with pytest.raises(TimeoutError):
                    limiter.acquire(timeout=0)

        if held == "database":
            with blocker:
                blocker.execute("BEGIN EXCLUSIVE")
                pool.submit(attempt).result(timeout=1)
        else:
            with limiter._lock if held == "mutex" else limiter._sqlite_bucket_lock:
                pool.submit(attempt).result(timeout=1)
        assert limiter._conn.execute("PRAGMA busy_timeout").fetchone() == original_timeout
        limiter.acquire(timeout=1)
