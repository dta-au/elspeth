"""SQL authority for privacy-preserving shared sliding-window quotas."""

from __future__ import annotations

import hashlib
import hmac
import math
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, final
from uuid import uuid4

from sqlalchemy import BigInteger, ColumnElement, Connection, Engine, String, Update, bindparam, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from elspeth.contracts.limiter_wait import limiter_wait_renewal
from elspeth.contracts.rate_limit import RunCallDecision
from elspeth.web.coordination.database_clock import database_now, database_now_column, database_now_value
from elspeth.web.sessions.models import rate_limit_buckets_table, rate_limit_events_table
from elspeth.web.sessions.time_normalization import restore_utc

RateLimitScope = Literal["composer", "write", "auth", "audit_readiness"]


class RateLimitPolicyMismatchError(SQLAlchemyError):
    """A replica disagrees with the policy of an unexpired shared bucket.

    Refuse through the existing database-unavailable paths. Replacing the
    bucket or incorporating policy into its digest would give mixed replicas
    separate capacity and silently weaken the shared quota.
    """


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """Admission outcome; retry seconds are rounded up to the expiry boundary."""

    allowed: bool
    retry_after: int


def _validate_request(scope: RateLimitScope, subject: str, limit: int, window_seconds: int) -> None:
    if scope not in {"composer", "write", "auth", "audit_readiness"}:
        raise ValueError("Unknown rate limit scope")
    _validate_budget(subject, limit, window_seconds)


def _validate_budget(subject: str, limit: int, window_seconds: int) -> None:
    if type(subject) is not str or not subject:
        raise ValueError("Rate limit subject must be a nonempty string")
    if type(limit) is not int or limit <= 0 or type(window_seconds) is not int or window_seconds <= 0:
        raise ValueError("Rate limit and window must be positive integers")


_MINUTE = timedelta(minutes=1)
_sqlite_turn = threading.Condition()
_sqlite_queue: deque[threading.Thread] = deque()
_sqlite_ready_at = 0.0
_bucket = rate_limit_buckets_table.c
_event = rate_limit_events_table.c
_policy = (_bucket.window_seconds, _bucket.request_limit, _bucket.expires_at)
_digest_param = bindparam("digest", type_=String)
_rate = bindparam("rate", type_=BigInteger)

# A new bucket has an empty interval until the same transaction stamps its
# first grant. Every committed bucket expires strictly after its update.
_LOCK_RUN_BUCKET = (
    pg_insert(rate_limit_buckets_table)
    .values(
        subject_digest=_digest_param,
        window_seconds=60,
        request_limit=_rate,
        updated_at=func.statement_timestamp(),
        expires_at=func.statement_timestamp(),
    )
    .on_conflict_do_update(index_elements=[_bucket.subject_digest], set_={"subject_digest": _digest_param})
    .returning(*_policy, (_bucket.updated_at == _bucket.expires_at).label("created"))
)


def _usage(now: datetime | ColumnElement[datetime]) -> tuple[ColumnElement[int], ColumnElement[datetime], ColumnElement[datetime]]:
    # Validate the stored summary against every event, including those about to expire.
    active = _event.expires_at > now
    return (
        func.count().filter(active).label("used"),
        func.min(_event.expires_at).filter(active).label("first_expiry"),
        func.max(_event.expires_at).label("last_expiry"),
    )


def _postgres_admission(clock: ColumnElement[datetime]) -> Update:
    # One post-lock snapshot. The aggregate cannot see the sibling DELETE.
    stamp = select(clock.label("database_now")).cte("stamp").prefix_with("MATERIALIZED")
    now = select(stamp.c.database_now).scalar_subquery()
    prune = delete(rate_limit_events_table).where(_event.subject_digest == _digest_param, _event.expires_at <= now).cte("prune")
    invalid = func.count().filter(_event.expires_at != _event.occurred_at + _MINUTE)
    live = (
        select(_digest_param.label("subject_digest"), *_usage(now), invalid.label("invalid"))
        .where(_event.subject_digest == _digest_param)
        .cte("live")
    )
    grant = (
        insert(rate_limit_events_table)
        .from_select(
            ["event_id", "subject_digest", "occurred_at", "expires_at"],
            select(bindparam("event", type_=String), _digest_param, now, now + _MINUTE).where(live.c.used < _rate),
        )
        .returning(_event.expires_at)
        .cte("granted")
    )
    expiry = select(grant.c.expires_at).scalar_subquery()
    return (
        update(rate_limit_buckets_table)
        .add_cte(prune)
        .where(_bucket.subject_digest == live.c.subject_digest)
        .values(request_limit=_rate, updated_at=now, expires_at=func.greatest(live.c.last_expiry, expiry))
        .returning(_bucket.updated_at, live.c.used, live.c.first_expiry, live.c.last_expiry, live.c.invalid, expiry.is_not(None))
    )


_ADMIT_RUN_CALL = _postgres_admission(database_now_column("postgresql"))


@final
class RepositoryRateLimitAuthority:
    """Serialize budgets by PostgreSQL bucket locks or SQLite write exclusion.

    Standalone admission owns its transaction. Composer admission instead uses
    the caller's exact sessions connection to commit a job and its quota event
    together. Neither path returns a connection or commits a caller transaction.
    Page cleanup runs before admission locks. Run counters clean up on creation.
    SQLite callers use the sessions engine's explicit BEGIN IMMEDIATE writes.
    """

    __slots__ = ("_engine", "_key", "_run_engine")
    _CLEANUP_BUCKETS = 32
    _CLEANUP_EVENTS = 256

    def __init__(self, engine: Engine, *, signing_key: bytes) -> None:
        if engine.dialect.name not in {"postgresql", "sqlite"}:
            raise ValueError("Shared rate limiting requires PostgreSQL or SQLite")
        if type(signing_key) is not bytes or len(signing_key) < 32:
            raise ValueError("Rate limit signing key must contain at least 32 bytes")
        self._engine = engine
        self._run_engine = engine.execution_options(isolation_level="READ COMMITTED") if engine.dialect.name == "postgresql" else engine
        self._key = hmac.digest(signing_key, b"elspeth:web:rate-limits:v1", hashlib.sha256)

    def _cleanup(self) -> None:
        with self._engine.begin() as conn:
            self._delete_expired(conn, database_now(conn))

    def _delete_expired(self, conn: Connection, now: datetime) -> None:
        query = (
            select(_bucket.subject_digest)
            .where(_bucket.expires_at <= now)
            .order_by(_bucket.expires_at, _bucket.subject_digest)
            .limit(self._CLEANUP_BUCKETS)
        )
        if conn.dialect.name == "postgresql":
            query = query.with_for_update(skip_locked=True)
        expired = conn.execute(query).scalars().all()
        if expired:
            # Keep the latest expiry until the last batch. Only empty parents can go.
            oldest = (
                select(_event.event_id)
                .where(_event.subject_digest.in_(expired), _event.expires_at <= now)
                .order_by(_event.subject_digest, _event.occurred_at)
                .limit(self._CLEANUP_EVENTS)
            )
            conn.execute(delete(rate_limit_events_table).where(_event.event_id.in_(oldest)))
            members = select(_event.event_id).where(_event.subject_digest == _bucket.subject_digest)
            conn.execute(delete(rate_limit_buckets_table).where(_bucket.subject_digest.in_(expired), ~members.exists()))

    def _digest(self, scope: str, subject: str) -> str:
        scope_key = hmac.digest(self._key, scope.encode("ascii"), hashlib.sha256)
        return hmac.new(scope_key, subject.encode("utf-8"), hashlib.sha256).hexdigest()

    @contextmanager
    def _run_transaction(self, stop: threading.Event | None) -> Iterator[Connection]:
        global _sqlite_ready_at
        if self._engine.dialect.name != "sqlite":
            with self._run_engine.begin() as conn:
                yield conn
            return
        caller = threading.current_thread()
        renew = limiter_wait_renewal()
        started = False
        with _sqlite_turn:
            _sqlite_queue.append(caller)
        try:
            while True:
                if stop is not None and stop.is_set():
                    raise InterruptedError
                with _sqlite_turn:
                    if _sqlite_turn.wait_for(lambda: _sqlite_queue[0] is caller, timeout=0.2):
                        break
                if renew is not None:
                    renew()
            if (stop or threading.Event()).wait(max(0, _sqlite_ready_at - time.monotonic())):
                raise InterruptedError
            with self._run_engine.begin() as conn:
                started = True
                yield conn
        finally:
            with _sqlite_turn:
                if started:
                    _sqlite_ready_at = time.monotonic() + 0.04
                _sqlite_queue.remove(caller)
                _sqlite_turn.notify_all()

    def admit_run_call(self, service: str, limit: int, *, stop: threading.Event | None = None) -> RunCallDecision:
        """Count one permission against this caller's rate, retaining all live grants."""
        _validate_budget(service, limit, 60)
        digest = self._digest("run_calls", service)
        with self._run_transaction(stop) as conn:
            postgres = conn.dialect.name == "postgresql"
            if postgres:
                conn.exec_driver_sql(
                    "SELECT pg_catalog.set_config('lock_timeout', '3s', true), pg_catalog.set_config('statement_timeout', '4s', true)"
                )
                window, stored, prior, created = conn.execute(_LOCK_RUN_BUCKET, {"digest": digest, "rate": limit}).one()
            else:
                # The Sessions engine reserves the SQLite writer at BEGIN.
                row = conn.execute(select(*_policy).where(_bucket.subject_digest == digest)).one_or_none()
                created = row is None
                window, stored, prior = (60, limit, None) if row is None else row
            if type(created) is not bool or type(window) is not int or window != 60 or type(stored) is not int or stored <= 0:
                raise RuntimeError("Invalid stored run call policy")
            if postgres:
                stamp, used, first, last, invalid, granted = conn.execute(
                    _ADMIT_RUN_CALL, {"digest": digest, "rate": limit, "event": str(uuid4())}
                ).one()
                if type(stamp) is not datetime or stamp.tzinfo is None:
                    raise RuntimeError("Invalid PostgreSQL run call timestamp")
                now = database_now_value(stamp)
            else:
                now = database_now(conn)
                if created:
                    conn.execute(
                        insert(rate_limit_buckets_table).values(
                            subject_digest=digest, window_seconds=60, request_limit=limit, updated_at=now, expires_at=now + _MINUTE
                        )
                    )
                # SQLite stamps milliseconds and SQLAlchemy persists six fractional digits.
                expected = func.strftime("%Y-%m-%d %H:%M:%f000", _event.occurred_at, "+60 seconds")
                invalid_intervals = func.count().filter(_event.expires_at.is_distinct_from(expected))
                used, first, last, invalid = conn.execute(
                    select(*_usage(now), invalid_intervals).where(_event.subject_digest == digest)
                ).one()
                conn.execute(delete(rate_limit_events_table).where(_event.subject_digest == digest, _event.expires_at <= now))
                granted = used < limit
                expiry = now + _MINUTE
                if granted:
                    conn.execute(
                        insert(rate_limit_events_table).values(
                            event_id=str(uuid4()), subject_digest=digest, occurred_at=now, expires_at=expiry
                        )
                    )
                if last is not None:
                    expiry = max(expiry, restore_utc(last)) if granted else restore_utc(last)
                conn.execute(
                    update(rate_limit_buckets_table)
                    .where(_bucket.subject_digest == digest)
                    .values(request_limit=limit, updated_at=now, expires_at=expiry)
                )
            if created != (last is None) or (not created and prior != last):
                raise RuntimeError("Invalid run call bucket expiry")
            if type(invalid) is not int or invalid != 0:
                raise RuntimeError("Invalid run call interval")
            if type(used) is not int or used < 0 or granted is not (used < limit) or (first is None) != (used == 0):
                raise RuntimeError("Invalid run call count")
            if first is not None and (type(first) is not datetime or (postgres and first.tzinfo is None) or restore_utc(first) <= now):
                raise RuntimeError("Invalid live run call expiry")
            wait = None if first is None else (restore_utc(first) - now).total_seconds()
            decision = RunCallDecision(granted, None if granted else wait)
            if created:
                self._delete_expired(conn, now)
        return decision

    def admit(self, *, scope: RateLimitScope, subject: str, limit: int, window_seconds: int = 60) -> RateLimitDecision:
        """Atomically prune, count and admit against fresh post-lock database time."""
        _validate_request(scope, subject, limit, window_seconds)
        self._cleanup()
        with self._engine.begin() as conn:
            return self.admit_on_connection(conn, scope=scope, subject=subject, limit=limit, window_seconds=window_seconds)

    def prepare_composer_admission(self, engine: Engine) -> None:
        """Validate database ownership and finish cleanup before session locking."""
        if engine is not self._engine:
            raise ValueError("Composer quota must use the same sessions engine")
        self._cleanup()

    def admit_on_connection(
        self, conn: Connection, *, scope: RateLimitScope, subject: str, limit: int, window_seconds: int = 60
    ) -> RateLimitDecision:
        """Consume quota in this exact existing transaction without cleanup/commit."""
        if conn.engine is not self._engine or not conn.in_transaction():
            raise ValueError("Quota admission requires an active transaction on the same sessions engine")
        _validate_request(scope, subject, limit, window_seconds)
        digest = self._digest(scope, subject)
        created_at = database_now(conn)
        bucket_insert = (
            pg_insert(rate_limit_buckets_table) if conn.dialect.name == "postgresql" else sqlite_insert(rate_limit_buckets_table)
        )
        conn.execute(
            bucket_insert.values(
                subject_digest=digest,
                window_seconds=window_seconds,
                request_limit=limit,
                updated_at=created_at,
                expires_at=created_at + timedelta(seconds=window_seconds),
            )
            # A no-op UPDATE acquires the existing row lock too, so cleanup
            # cannot delete the bucket between this upsert and the read.
            .on_conflict_do_update(index_elements=[rate_limit_buckets_table.c.subject_digest], set_={"subject_digest": digest})
        )
        bucket_query = select(*_policy).where(_bucket.subject_digest == digest)
        if conn.dialect.name == "postgresql":
            bucket_query = bucket_query.with_for_update()
        bucket = conn.execute(bucket_query).one()
        now = database_now(conn)
        conn.execute(
            delete(rate_limit_events_table).where(
                rate_limit_events_table.c.subject_digest == digest, rate_limit_events_table.c.expires_at <= now
            )
        )
        count, earliest = conn.execute(
            select(func.count(), func.min(rate_limit_events_table.c.expires_at)).where(rate_limit_events_table.c.subject_digest == digest)
        ).one()
        # A cleanup batch can leave an expired bucket for its own admission to finish.
        if (bucket.window_seconds != window_seconds or bucket.request_limit != limit) and (count or restore_utc(bucket.expires_at) > now):
            raise RateLimitPolicyMismatchError("Rate limit policy disagrees with active bucket")
        if count >= limit:
            if not isinstance(earliest, datetime) or (conn.dialect.name == "postgresql" and earliest.tzinfo is None):
                raise RuntimeError("Rate limit event expiry must be a database datetime")
            return RateLimitDecision(False, max(1, math.ceil((restore_utc(earliest) - now).total_seconds())))
        expires_at = now + timedelta(seconds=window_seconds)
        conn.execute(
            insert(rate_limit_events_table).values(event_id=str(uuid4()), subject_digest=digest, occurred_at=now, expires_at=expires_at)
        )
        conn.execute(
            update(rate_limit_buckets_table)
            .where(rate_limit_buckets_table.c.subject_digest == digest)
            .values(updated_at=now, expires_at=expires_at, window_seconds=window_seconds, request_limit=limit)
        )
        return RateLimitDecision(True, 0)


class ComposerQuotaExceeded(Exception):
    """A fresh job and its quota event must both roll back on this refusal."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("Composer rate limit exceeded")
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class ComposerQuotaAdmission:
    """Mandatory composer-scoped quota configuration for durable admission."""

    authority: RepositoryRateLimitAuthority
    limit: int

    def __post_init__(self) -> None:
        if type(self.authority) is not RepositoryRateLimitAuthority or type(self.limit) is not int or self.limit <= 0:
            raise ValueError("Composer quota requires an exact SQL authority and positive limit")

    def prepare(self, engine: Engine) -> None:
        self.authority.prepare_composer_admission(engine)

    def check_on_connection(self, conn: Connection, subject: str) -> None:
        decision = self.authority.admit_on_connection(conn, scope="composer", subject=subject, limit=self.limit)
        if not decision.allowed:
            raise ComposerQuotaExceeded(decision.retry_after)
