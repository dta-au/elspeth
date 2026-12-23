"""Which errors say that the Landscape database gave no answer.

Every database error here is a real one: SQLite raised it, and SQLAlchemy
wrapped it while a statement ran on a real engine.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.pool import QueuePool

from elspeth.core.landscape import unanswered
from elspeth.core.landscape.database import SQLiteBeginBusy
from elspeth.core.landscape.errors import LandscapePostCommitError, LandscapeRecordError
from elspeth.core.landscape.schema import RunSourceLifecycleState
from elspeth.core.landscape.source_lifecycle import incomplete_sources
from elspeth.core.landscape.unanswered import store_unanswered_reason, watch_engine_errors
from elspeth.core.payload_ledger.durability import PayloadCommitUnknown
from tests.fixtures.landscape_outage import SqliteFault, StatementFault, real_sqlite_error


def _engine(tmp_path: Path, name: str) -> Engine:
    return create_engine(f"sqlite:///{tmp_path / name}")


def _failed_statement(engine: Engine, kind: SqliteFault, tmp_path: Path) -> DBAPIError:
    """Run one statement on ``engine`` that fails with the named SQLite error, and return what SQLAlchemy raised."""
    fault = StatementFault(engine, real_sqlite_error(kind, tmp_path / "faults"))
    fault.arm()
    with pytest.raises(DBAPIError) as raised, engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    assert isinstance(raised.value.orig, sqlite3.Error)
    return raised.value


def _wrapped(error: BaseException, wrapper: type[LandscapeRecordError] = LandscapeRecordError) -> LandscapeRecordError:
    """Wrap as a repository does: an owned error raised from the database error."""
    try:
        raise wrapper("the statement failed") from error
    except LandscapeRecordError as wrapped:
        return wrapped


def test_a_held_lock_on_a_watched_engine_is_no_answer(tmp_path: Path) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)

    error = _failed_statement(engine, "busy", tmp_path)

    assert store_unanswered_reason(error) == "lock"
    assert store_unanswered_reason(_wrapped(error)) == "lock"


def test_an_error_is_followed_for_one_wrap_only(tmp_path: Path) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)
    error = _failed_statement(engine, "busy", tmp_path)

    assert store_unanswered_reason(_wrapped(_wrapped(error))) is None


def test_an_error_after_the_row_was_written_is_an_answer(tmp_path: Path) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)
    error = _failed_statement(engine, "busy", tmp_path)

    assert store_unanswered_reason(_wrapped(error, LandscapePostCommitError)) is None


@pytest.mark.parametrize("kind", ["full", "corrupt"])
def test_a_full_disk_and_a_corrupt_file_are_answers(tmp_path: Path, kind: SqliteFault) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)

    error = _failed_statement(engine, kind, tmp_path)

    assert store_unanswered_reason(error) is None
    assert store_unanswered_reason(_wrapped(error)) is None


def test_the_same_error_from_an_engine_that_is_not_watched_is_not_named(tmp_path: Path) -> None:
    """A plugin's own database is not the audit database, whatever its error looks like."""
    watch_engine_errors(_engine(tmp_path, "audit.db"))
    plugin_engine = _engine(tmp_path, "plugin.db")

    error = _failed_statement(plugin_engine, "busy", tmp_path)

    assert store_unanswered_reason(error) is None
    assert store_unanswered_reason(_wrapped(error)) is None


def test_watching_twice_is_watching_once(tmp_path: Path) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)
    watch_engine_errors(engine)

    assert store_unanswered_reason(_failed_statement(engine, "busy", tmp_path)) == "lock"


def test_a_pool_with_no_free_connection_is_no_answer(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}", poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=0.01)
    watch_engine_errors(engine)

    with engine.connect(), pytest.raises(PoolTimeoutError) as raised:
        engine.connect()

    assert store_unanswered_reason(raised.value) == "pool_timeout"
    assert store_unanswered_reason(_wrapped(raised.value)) == "pool_timeout"


def test_the_owned_lock_and_commit_errors_are_no_answer() -> None:
    assert store_unanswered_reason(SQLiteBeginBusy("the write lock was not obtained")) == "lock"
    assert store_unanswered_reason(PayloadCommitUnknown("the commit was sent and not confirmed")) == "commit_unknown"


def test_a_cancelled_statement_is_not_named_from_a_limit_that_an_earlier_step_left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)
    error = _failed_statement(engine, "busy", tmp_path)
    monkeypatch.setattr(unanswered, "transient_reason", lambda exc, engine: "statement_timeout")

    assert store_unanswered_reason(error) is None


@pytest.mark.parametrize(
    "error",
    [RuntimeError("a plugin failed"), ValueError("bad input"), LandscapeRecordError("no cause"), SQLAlchemyError("not a driver error")],
)
def test_other_errors_are_not_named(error: BaseException) -> None:
    assert store_unanswered_reason(error) is None


_ALL_STATES = [state.value for state in RunSourceLifecycleState]


def test_only_exhausted_and_loaded_are_complete() -> None:
    assert incomplete_sources({state: state for state in _ALL_STATES}) == {
        "ready": "ready",
        "loading": "loading",
        "interrupted": "interrupted",
    }
