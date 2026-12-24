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

from elspeth.contracts.errors import AuditIntegrityError, OrchestrationInvariantError
from elspeth.contracts.payload_identity import PayloadLedgerError
from elspeth.core.landscape import unanswered
from elspeth.core.landscape.database import SQLiteBeginBusy
from elspeth.core.landscape.errors import (
    LandscapePostCommitError,
    LandscapeRecordError,
    LandscapeRecordNotFoundError,
    SinkEffectLeaseLiveError,
)
from elspeth.core.landscape.schema import RunSourceLifecycleState
from elspeth.core.landscape.source_lifecycle import incomplete_sources
from elspeth.core.landscape.unanswered import store_unanswered_reason, watch_engine_errors
from elspeth.core.payload_ledger.arbitration import PayloadContentionError, PayloadDeadlineError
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


def _wrapped(error: BaseException, wrapper: type[AuditIntegrityError] = LandscapeRecordError) -> AuditIntegrityError:
    """Wrap as a repository does: an owned error raised from the database error."""
    try:
        raise wrapper("the statement failed") from error
    except AuditIntegrityError as wrapped:
        return wrapped


def _while_handling(first: BaseException, second: BaseException) -> BaseException:
    """``second`` as it is when raised by the handler of ``first``."""
    second.__context__ = first
    return second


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


def test_the_engines_own_failure_to_record_a_failure_is_opened_once(tmp_path: Path) -> None:
    """While the database is away the engine cannot record the first error either, and wraps the second one."""
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)
    error = _failed_statement(engine, "busy", tmp_path)

    assert store_unanswered_reason(_wrapped(error, AuditIntegrityError)) == "lock"
    assert store_unanswered_reason(_wrapped(_wrapped(error), AuditIntegrityError)) == "lock"
    assert store_unanswered_reason(_wrapped(SQLiteBeginBusy("no write lock"), AuditIntegrityError)) == "lock"
    assert store_unanswered_reason(_wrapped(_wrapped(error, AuditIntegrityError), AuditIntegrityError)) is None
    assert store_unanswered_reason(_wrapped(_wrapped(error, LandscapePostCommitError), AuditIntegrityError)) == "lock"
    assert store_unanswered_reason(_wrapped(_failed_statement(engine, "full", tmp_path), AuditIntegrityError)) is None
    assert store_unanswered_reason(_wrapped(RuntimeError("a plugin failed"), AuditIntegrityError)) is None
    assert store_unanswered_reason(AuditIntegrityError("a finding of its own")) is None


@pytest.mark.parametrize(
    "finding", [AuditIntegrityError("a stored row does not match"), OrchestrationInvariantError("an engine rule broke")]
)
def test_a_finding_that_was_being_handled_when_the_database_went_away_is_still_a_finding(tmp_path: Path, finding: Exception) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)

    raw = _while_handling(finding, _failed_statement(engine, "busy", tmp_path))
    assert store_unanswered_reason(raw) is None
    assert store_unanswered_reason(_wrapped(raw)) is None
    assert store_unanswered_reason(_wrapped(_wrapped(raw), AuditIntegrityError)) is None

    # What was being handled was the same outage, or an error of a plugin: neither says anything about the record.
    for first in (_wrapped(_failed_statement(engine, "busy", tmp_path), AuditIntegrityError), RuntimeError("a plugin failed")):
        again = _while_handling(first, _failed_statement(engine, "busy", tmp_path))
        assert store_unanswered_reason(_wrapped(again, AuditIntegrityError)) == "lock"


_LEDGER_WAITS = [
    (SQLiteBeginBusy("the write lock was not obtained"), "lock"),
    (PayloadContentionError("the lock was not obtained"), "lock"),
    (PayloadDeadlineError("the time ran out"), "deadline"),
    (PayloadCommitUnknown("the commit was sent and not confirmed"), "commit_unknown"),
]


@pytest.mark.parametrize(("error", "reason"), _LEDGER_WAITS)
def test_an_owned_wait_error_is_no_answer_bare_and_behind_each_wrapper(error: Exception, reason: str) -> None:
    """None of these asks for a cause: a lock that was not obtained and time that ran out say nothing about the run."""
    assert store_unanswered_reason(error) == reason
    for wrapper in (LandscapeRecordError, LandscapePostCommitError, AuditIntegrityError):
        assert store_unanswered_reason(_wrapped(error, wrapper)) == reason
    for inner in (LandscapeRecordError, LandscapePostCommitError):
        assert store_unanswered_reason(_wrapped(_wrapped(error, inner), AuditIntegrityError)) == reason


@pytest.mark.parametrize("wrapper", [LandscapeRecordError, LandscapePostCommitError, AuditIntegrityError])
def test_any_other_payload_error_is_an_answer(wrapper: type[AuditIntegrityError]) -> None:
    error = PayloadLedgerError("the stored registration contradicts the record")

    assert store_unanswered_reason(error) is None
    assert store_unanswered_reason(_wrapped(error, wrapper)) is None


def test_an_outage_right_after_a_row_was_written_is_no_answer_and_a_failure_then_is_an_answer(tmp_path: Path) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)

    assert store_unanswered_reason(_wrapped(_failed_statement(engine, "busy", tmp_path), LandscapePostCommitError)) == "lock"
    for answer in (_failed_statement(engine, "full", tmp_path), OSError("the payload file"), AuditIntegrityError("the row is gone")):
        assert store_unanswered_reason(_wrapped(answer, LandscapePostCommitError)) is None
    assert store_unanswered_reason(LandscapePostCommitError("no cause")) is None


def test_a_wait_error_that_was_being_handled_does_not_make_the_next_one_a_finding(tmp_path: Path) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)
    first = _wrapped(PayloadContentionError("the lock was not obtained"), LandscapePostCommitError)

    assert store_unanswered_reason(_while_handling(first, _failed_statement(engine, "busy", tmp_path))) == "lock"


def test_a_finding_inside_a_group_is_still_a_finding(tmp_path: Path) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)
    finding = AuditIntegrityError("a stored row does not match")
    plugin_error = RuntimeError("a plugin failed")

    for group in (
        ExceptionGroup("together", [plugin_error, finding]),
        ExceptionGroup("outer", [ExceptionGroup("inner", [finding]), plugin_error]),
    ):
        assert store_unanswered_reason(_while_handling(group, _failed_statement(engine, "busy", tmp_path))) is None
    harmless = ExceptionGroup("together", [plugin_error, _wrapped(PayloadContentionError("the lock was not obtained"))])
    assert store_unanswered_reason(_while_handling(harmless, _failed_statement(engine, "busy", tmp_path))) == "lock"


def test_a_group_is_no_answer_only_when_every_member_is(tmp_path: Path) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)
    held = _failed_statement(engine, "busy", tmp_path)
    ledger = _wrapped(PayloadDeadlineError("the step used up its time"))

    both = BaseExceptionGroup("together", [held, ledger])
    assert store_unanswered_reason(both) == "lock"
    assert store_unanswered_reason(ExceptionGroup("outer", [ExceptionGroup("inner", [ledger]), held])) == "deadline"
    for wrapper in (AuditIntegrityError, LandscapeRecordError):
        assert store_unanswered_reason(_wrapped(both, wrapper)) == "lock"

    for answer in (_failed_statement(engine, "full", tmp_path), RuntimeError("a plugin failed"), AuditIntegrityError("a finding")):
        mixed = ExceptionGroup("together", [held, answer])
        assert store_unanswered_reason(mixed) is None
        assert store_unanswered_reason(_wrapped(mixed)) is None


def test_a_group_that_leads_back_to_itself_is_judged_once(tmp_path: Path) -> None:
    """An error may be raised from a group that it is a member of."""
    first = AuditIntegrityError("the failure could not be recorded")
    group = ExceptionGroup("together", [first, PayloadContentionError("the lock was not obtained")])
    first.__cause__ = group

    assert store_unanswered_reason(first) is None
    assert store_unanswered_reason(group) is None


@pytest.mark.parametrize(
    "answer",
    [
        SinkEffectLeaseLiveError("another worker owns this effect"),
        LandscapeRecordNotFoundError("the row is not there"),
    ],
)
def test_a_record_error_with_a_meaning_of_its_own_is_an_answer(tmp_path: Path, answer: LandscapeRecordError) -> None:
    engine = _engine(tmp_path, "audit.db")
    watch_engine_errors(engine)
    answer.__cause__ = _failed_statement(engine, "busy", tmp_path)

    assert store_unanswered_reason(answer) is None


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
