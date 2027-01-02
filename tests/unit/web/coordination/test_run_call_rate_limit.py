"""One rolling execution allowance per service in the Sessions store."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy import Engine, func, select, update
from sqlalchemy.exc import OperationalError

from elspeth.contracts.rate_limit import RunCallCounter, RunCallDecision
from elspeth.web.coordination import rate_limit_authority
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.coordination.rate_limit_authority import RateLimitPolicyMismatchError, RateLimitScope, RepositoryRateLimitAuthority
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import rate_limit_buckets_table as buckets
from elspeth.web.sessions.models import rate_limit_events_table as events
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.time_normalization import restore_utc

_KEY = b"s" * 32


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    try:
        initialize_session_schema(engine)
        with engine.connect() as conn:
            instant = database_now(conn)
        monkeypatch.setattr(rate_limit_authority, "database_now", lambda conn: instant)
        yield engine
    finally:
        engine.dispose()


def test_exact_service_survives_restart_and_page_policy_is_independent(store: Engine) -> None:
    authority = RepositoryRateLimitAuthority(store, signing_key=_KEY)
    counter: RunCallCounter = authority.admit_run_call
    names = ("api.example", "api_example", "API.example")
    for name in names:
        assert counter(name, 1) == RunCallDecision(True, None)
    assert authority.admit(scope="composer", subject=names[0], limit=1).allowed
    with pytest.raises(RateLimitPolicyMismatchError):
        authority.admit(scope="composer", subject=names[0], limit=2)
    with pytest.raises(ValueError):
        authority.admit(scope=cast(RateLimitScope, "run_calls"), subject=names[0], limit=2)
    store.dispose()
    reopened = create_session_engine(str(store.url))
    try:
        peer = RepositoryRateLimitAuthority(reopened, signing_key=_KEY)
        for name in names:
            assert not peer.admit_run_call(name, 1).allowed
        with reopened.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(events)) == 4
    finally:
        reopened.dispose()


@pytest.mark.parametrize(("name", "rate"), [("", 1), (None, 1), ("svc", True), ("svc", 0), ("svc", -1), ("svc", 1.5)])
def test_invalid_request_never_creates_a_counter(store: Engine, name: str, rate: int) -> None:
    with pytest.raises(ValueError):
        RepositoryRateLimitAuthority(store, signing_key=_KEY).admit_run_call(name, rate)
    with store.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(buckets)) == 0


def test_rate_change_uses_the_same_live_events_and_exact_expiry(store: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    with store.connect() as conn:
        now = database_now(conn)
    monkeypatch.setattr(rate_limit_authority, "database_now", lambda conn: now)
    ask = RepositoryRateLimitAuthority(store, signing_key=_KEY).admit_run_call
    assert ask("service", 1).allowed
    now += timedelta(milliseconds=250)
    assert ask("service", 2).allowed
    assert ask("service", 1) == RunCallDecision(False, 59.75)
    with store.connect() as conn:
        assert conn.scalar(select(buckets.c.request_limit)) == 1
    now += timedelta(seconds=59.75)
    assert ask("service", 1) == RunCallDecision(False, 0.25)
    assert ask("service", 2).allowed
    with store.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(events)) == 2
    now += timedelta(seconds=60)
    assert ask("service", 1).allowed


@pytest.mark.parametrize("older", [0, 33])
def test_cleanup_keeps_latest_expiry_and_runs_only_on_creation(store: Engine, monkeypatch: pytest.MonkeyPatch, older: int) -> None:
    with store.connect() as conn:
        now = database_now(conn)
    monkeypatch.setattr(rate_limit_authority, "database_now", lambda conn: now)
    authority = RepositoryRateLimitAuthority(store, signing_key=_KEY)
    ask = authority.admit_run_call
    summary = select(buckets.c.expires_at).where(buckets.c.subject_digest == authority._digest("run_calls", "0"))
    for index in range(older + 1):
        assert ask(str(index), 1).allowed
    now += timedelta(seconds=65)
    assert ask("0", 2).allowed
    now -= timedelta(seconds=5)
    assert ask("0", 2).allowed
    with store.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(buckets)) == older + 1
        assert restore_utc(conn.execute(summary).scalar_one()) == now + timedelta(seconds=65)
    now += timedelta(seconds=60)
    assert ask("new", 1).allowed
    with store.connect() as conn:
        assert restore_utc(conn.execute(summary).scalar_one()) == now + timedelta(seconds=5)
        assert conn.scalar(select(func.count()).select_from(buckets)) == (3 if older else 2)
        assert conn.scalar(select(func.count()).select_from(events)) == (4 if older else 3)
    assert ask("0", 1) == RunCallDecision(False, 5.0)


@pytest.mark.parametrize("expiry", [0, 10, 61])
@pytest.mark.parametrize("cleanup", ["run", "page"])
def test_only_the_service_with_a_damaged_summary_refuses(store: Engine, monkeypatch: pytest.MonkeyPatch, expiry: int, cleanup: str) -> None:
    authority = RepositoryRateLimitAuthority(store, signing_key=_KEY)
    assert authority.admit_run_call("damaged", 1).allowed
    with store.begin() as conn:
        start = restore_utc(conn.execute(select(events.c.occurred_at)).scalar_one())
        conn.execute(update(buckets).values(expires_at=start + timedelta(seconds=expiry)))
        original = conn.execute(select(events)).one()
    monkeypatch.setattr(rate_limit_authority, "database_now", lambda conn: start + timedelta(seconds=11))
    if cleanup == "page":
        assert authority.admit(scope="write", subject="other", limit=1).allowed
    else:
        assert authority.admit_run_call("other", 1).allowed
    with pytest.raises(RuntimeError):
        authority.admit_run_call("damaged", 2)
    with store.connect() as conn:
        assert conn.execute(select(events).where(events.c.event_id == original.event_id)).one() == original
    assert authority.admit_run_call("healthy", 1).allowed


def test_cleanup_advances_in_bounded_event_batches(store: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    authority = RepositoryRateLimitAuthority(store, signing_key=_KEY)
    with store.connect() as conn:
        now = database_now(conn)
    monkeypatch.setattr(rate_limit_authority, "database_now", lambda conn: now)
    for _ in range(257):
        assert authority.admit_run_call("busy", 257).allowed
        now += timedelta(milliseconds=1)
    now += timedelta(minutes=1)
    assert authority.admit_run_call("another", 1).allowed
    with store.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(events)) == 2
        assert conn.scalar(select(func.count()).select_from(buckets)) == 2
    assert authority.admit_run_call("busy", 1).allowed
    with store.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(events)) == 2


@pytest.mark.parametrize("damage", [{"window_seconds": 61}, {"request_limit": 1.5}])
def test_invalid_stored_policy_rolls_back(store: Engine, damage: dict[str, float]) -> None:
    ask = RepositoryRateLimitAuthority(store, signing_key=_KEY).admit_run_call
    assert ask("service", 1).allowed
    with store.begin() as conn:
        conn.execute(update(buckets).values(**damage))
    with pytest.raises(RuntimeError):
        ask("service", 2)
    with store.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(events)) == 1
        row = conn.execute(select(buckets)).mappings().one()
        assert all(row[key] == value for key, value in damage.items())


@pytest.mark.parametrize("offset", [-1, 61])
def test_invalid_event_interval_rolls_back_even_when_expired(store: Engine, offset: int) -> None:
    ask = RepositoryRateLimitAuthority(store, signing_key=_KEY).admit_run_call
    assert ask("service", 1).allowed
    with store.begin() as conn:
        start = conn.execute(select(events.c.occurred_at)).scalar_one()
        damaged = start + timedelta(seconds=offset)
        conn.execute(update(events).values(expires_at=damaged))
    with pytest.raises(RuntimeError):
        ask("service", 2)
    with store.connect() as conn:
        assert conn.execute(select(events.c.expires_at)).scalar_one() == damaged


@pytest.mark.parametrize("age", [0, 60])
def test_interval_check_is_independent_of_the_expiry_summary(store: Engine, monkeypatch: pytest.MonkeyPatch, age: int) -> None:
    ask = RepositoryRateLimitAuthority(store, signing_key=_KEY).admit_run_call
    assert ask("service", 1).allowed
    with store.begin() as conn:
        start = restore_utc(conn.execute(select(events.c.occurred_at)).scalar_one())
        conn.execute(update(events).values(occurred_at=start - timedelta(seconds=1)))
    monkeypatch.setattr(rate_limit_authority, "database_now", lambda conn: start + timedelta(seconds=age))
    with pytest.raises(RuntimeError):
        ask("service", 2)
    with store.connect() as conn:
        assert restore_utc(conn.execute(select(events.c.occurred_at)).scalar_one()) == start - timedelta(seconds=1)


def test_lost_commit_answer_consumes_capacity_without_returning_permission(store: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    ask = RepositoryRateLimitAuthority(store, signing_key=_KEY).admit_run_call
    commit = store.dialect.do_commit

    def lose_answer(connection) -> None:
        commit(connection)
        raise OperationalError("commit", {}, ConnectionError())

    with monkeypatch.context() as patch:
        patch.setattr(store.dialect, "do_commit", lose_answer)
        with pytest.raises(OperationalError):
            ask("service", 2)
    assert ask("service", 2).allowed
    assert not ask("service", 2).allowed
    with store.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(events)) == 2
