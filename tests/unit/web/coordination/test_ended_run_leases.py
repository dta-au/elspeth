"""The first step of a run recovery pass, at the store: a server's own run leases that ran out are released, and nothing else is.

A run's lease row that ran out stays in the store as its server's when the
release got no answer in time, and when the process that held it was killed and
a new one took its instance id. The step releases exactly such a row. What is
in the way of it afterwards goes on by the rules as they stand.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, DateTime, Engine, event, insert, literal, null, select, update
from sqlalchemy.exc import DataError, IntegrityError, OperationalError
from structlog.testing import capture_logs
from tests.helpers.session_fences import seed_session_operation_fence
from tests.unit.web.conftest import _make_session

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.core.landscape.database import sqlite_result_code
from elspeth.web.coordination.repository import (
    OperationIdentity,
    SessionOperationConflictError,
    SessionOperationRecordDamagedError,
    _lease_row_as_written,
    _stored_value_is_undecodable,
)
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.sessions.models import composition_states_table, runs_table, session_operation_fences_table

_SERVER = "this-server"
_OTHER_SERVER = "another-server"
_fences = session_operation_fences_table


def _session(engine: Engine) -> str:
    session_id = str(uuid4())
    with engine.begin() as connection:
        _make_session(connection, session_id=session_id)
        seed_session_operation_fence(connection, session_id, owner_instance_id="seed")
    return session_id


def _hold(
    engine: Engine,
    session_id: str,
    *,
    kind: SessionOperationKind = SessionOperationKind.EXECUTE,
    owner: str = _SERVER,
    ran_out: bool = True,
    released: bool = False,
    identity: OperationIdentity | None = None,
) -> OperationIdentity:
    """Put the session's lease row into the state a lease of ``kind`` held by ``owner`` leaves it in."""
    identity = identity if identity is not None else OperationIdentity(uuid4().hex, uuid4().hex)
    now = datetime.now(UTC)
    deadline = now - timedelta(hours=1) if ran_out else now + timedelta(hours=1)
    with engine.begin() as connection:
        epoch = connection.execute(select(_fences.c.operation_epoch).where(_fences.c.session_id == session_id)).scalar_one()
        connection.execute(
            update(_fences)
            .where(_fences.c.session_id == session_id)
            .values(
                operation_id=identity.operation_id,
                lease_token=identity.lease_token,
                operation_kind=kind.value,
                owner_instance_id=owner,
                operation_epoch=epoch + 1,
                lease_expires_at=deadline,
                released_at=deadline if released else None,
            )
        )
    return identity


def _row(engine: Engine, session_id: str) -> dict[str, Any]:
    with engine.connect() as connection:
        return dict(connection.execute(select(_fences).where(_fences.c.session_id == session_id)).mappings().one())


def _run(engine: Engine, session_id: str) -> str:
    """A running run of the session, with the saved state its row refers to."""
    state_id, run_id, now = str(uuid4()), str(uuid4()), datetime.now(UTC)
    with engine.begin() as connection:
        connection.execute(
            insert(composition_states_table).values(
                id=state_id, session_id=session_id, version=1, is_valid=True, provenance="session_seed", created_at=now
            )
        )
        connection.execute(
            insert(runs_table).values(
                id=run_id, session_id=session_id, state_id=state_id, status="running", started_at=now, rows_processed=0, rows_failed=0
            )
        )
    return run_id


def _no_row_is_left(_session_id: str, _error: Exception) -> bool:
    return False


def _nothing_to_tell(_session_id: str) -> None:
    return None


def _step(authority: SQLiteLocalSessionOperationAuthority, **given: Any) -> int:
    """One step. ``held`` is given here as the set that the process names when it is asked."""
    request: dict[str, Any] = {
        "owner_instance_id": _SERVER,
        "held": frozenset(),
        "live_run_ids": frozenset(),
        "row_is_left": _no_row_is_left,
        "row_stays": _nothing_to_tell,
    }
    request.update(given)
    named = request["held"]
    request["held"] = lambda: named
    return authority.release_ended_run_leases(**request)


@pytest.fixture
def authority(engine: Engine) -> SQLiteLocalSessionOperationAuthority:
    return SQLiteLocalSessionOperationAuthority(engine)


def test_a_run_lease_that_ran_out_is_released_once_and_as_the_exact_row(engine: Engine, authority: Any) -> None:
    session_id = _session(engine)
    identity = _hold(engine, session_id)
    before = _row(engine, session_id)

    assert _step(authority) == 1

    after = _row(engine, session_id)
    assert after["released_at"] is not None
    # Nothing but the release: the same operation, token, epoch, owner, kind and deadline.
    assert {**after, "released_at": None} == before
    assert (after["operation_id"], after["lease_token"]) == (identity.operation_id, identity.lease_token)
    # Nothing is left to release.
    assert _step(authority) == 0
    assert _row(engine, session_id) == after


def test_every_such_row_of_this_server_is_released_and_no_other(engine: Engine, authority: Any) -> None:
    first, second, turn, foreign = (_session(engine) for _ in range(4))
    _hold(engine, first)
    _hold(engine, second)
    _hold(engine, turn, kind=SessionOperationKind.COMPOSE)
    _hold(engine, foreign, owner=_OTHER_SERVER)
    untouched = {session_id: _row(engine, session_id) for session_id in (turn, foreign)}

    assert _step(authority) == 2

    assert _row(engine, first)["released_at"] is not None
    assert _row(engine, second)["released_at"] is not None
    assert {session_id: _row(engine, session_id) for session_id in (turn, foreign)} == untouched


def test_a_lease_that_has_not_run_out_is_left(engine: Engine, authority: Any) -> None:
    session_id = _session(engine)
    _hold(engine, session_id, ran_out=False)
    before = _row(engine, session_id)

    assert _step(authority) == 0
    assert _row(engine, session_id) == before


def test_a_lease_this_process_has_an_open_obligation_for_is_left(engine: Engine, authority: Any) -> None:
    """Its worker may still be in a call: the lease has run out, and it is not released from under it."""
    session_id = _session(engine)
    identity = _hold(engine, session_id)
    before = _row(engine, session_id)

    assert _step(authority, held=frozenset({identity})) == 0
    assert _row(engine, session_id) == before
    # An obligation for another lease holds nothing here.
    assert _step(authority, held=frozenset({OperationIdentity(uuid4().hex, uuid4().hex)})) == 1


def test_a_lease_that_this_process_takes_while_the_step_reads_its_rows_is_left(engine: Engine, authority: Any) -> None:
    """The process is asked for its obligations after the rows are read, so a row the step finds is never ahead of its obligation."""
    session_id = _session(engine)
    opened: set[OperationIdentity] = set()

    def taken_as_the_step_begins(*_statement: Any) -> None:
        if not opened:
            # The obligation first and its row after it, as a lease is taken; and the lease runs out at once.
            identity = OperationIdentity(uuid4().hex, uuid4().hex)
            opened.add(identity)
            _hold(engine, session_id, identity=identity)

    event.listen(engine, "before_cursor_execute", taken_as_the_step_begins)
    try:
        released = authority.release_ended_run_leases(
            owner_instance_id=_SERVER,
            held=lambda: frozenset(opened),
            live_run_ids=frozenset(),
            row_is_left=_no_row_is_left,
            row_stays=_nothing_to_tell,
        )
    finally:
        event.remove(engine, "before_cursor_execute", taken_as_the_step_begins)

    assert released == 0
    (identity,) = opened
    row = _row(engine, session_id)
    assert (row["operation_id"], row["lease_token"], row["released_at"]) == (identity.operation_id, identity.lease_token, None)


def test_a_lease_whose_run_still_has_a_worker_in_this_process_is_left(engine: Engine, authority: Any) -> None:
    session_id, other_session_id = _session(engine), _session(engine)
    _hold(engine, session_id)
    run_id, other_run_id = _run(engine, session_id), _run(engine, other_session_id)
    before = _row(engine, session_id)

    assert _step(authority, live_run_ids=frozenset({run_id})) == 0
    assert _row(engine, session_id) == before
    # A worker for a run of another session holds nothing here.
    assert _step(authority, live_run_ids=frozenset({other_run_id})) == 1


@pytest.mark.parametrize(
    "kind", [kind for kind in SessionOperationKind if kind not in {SessionOperationKind.EXECUTE, SessionOperationKind.BLOB_READ}]
)
def test_a_lease_of_another_kind_is_never_touched(engine: Engine, authority: Any, kind: SessionOperationKind) -> None:
    """A turn, an archive, a fork: whatever holds such a row settles it by its own rules."""
    session_id = _session(engine)
    _hold(engine, session_id, kind=kind)
    before = _row(engine, session_id)

    assert _step(authority) == 0
    assert _row(engine, session_id) == before


def test_the_row_of_another_server_is_never_touched(engine: Engine, authority: Any) -> None:
    session_id = _session(engine)
    _hold(engine, session_id, owner=_OTHER_SERVER)
    before = _row(engine, session_id)

    assert _step(authority) == 0
    assert _row(engine, session_id) == before


def test_a_row_that_is_released_already_is_left(engine: Engine, authority: Any) -> None:
    session_id = _session(engine)
    _hold(engine, session_id, released=True)
    before = _row(engine, session_id)

    assert _step(authority) == 0
    assert _row(engine, session_id) == before


def test_a_row_that_a_later_lease_took_since_it_was_found_is_left(engine: Engine, authority: Any) -> None:
    """The step finds its rows first and locks each session afterwards: what it releases is the row it found."""
    session_id = _session(engine)
    _hold(engine, session_id)
    actual = authority._locked_transaction
    later: list[dict[str, Any]] = []

    @contextmanager
    def taken_before_the_lock(locked_session_id: str) -> Iterator[Connection]:
        # A later lease of this same server has the row by now, and it has run out as well.
        _hold(engine, locked_session_id)
        later.append(_row(engine, locked_session_id))
        with actual(locked_session_id) as connection:
            yield connection

    authority._locked_transaction = taken_before_the_lock

    assert _step(authority) == 0
    assert _row(engine, session_id) == later[0]


# What a damaged lease record holds, and the class of the error its read meets. The deadline may not be NULL: the store refuses that write.
DAMAGED_DEADLINES = {
    "a text that is no time": ("lease_expires_at = 'no time'", "ValueError"),
    "a number": ("lease_expires_at = 5", "TypeError"),
    "a text that is no UTF-8": ("lease_expires_at = CAST(X'ff' AS TEXT)", "OperationalError"),
}
# A row of this server that ran out and cannot be read: the step meets these. The last two are read without an error of the
# store, and are of another type than this release writes.
DAMAGED_ENDED_ROWS = {
    **DAMAGED_DEADLINES,
    "a token that is no UTF-8": ("lease_token = CAST(X'fd' AS TEXT)", "OperationalError"),
    "an epoch that is a text": ("operation_epoch = 'seven'", "TypeError"),
    "a token that is no text": ("lease_token = X'fd'", "TypeError"),
}
DAMAGED_RECORDS = {**DAMAGED_ENDED_ROWS, "an owner that is no UTF-8": ("owner_instance_id = CAST(X'fe' AS TEXT)", "OperationalError")}


def damage_the_record(engine: Engine, session_id: str, damage: str = "a text that is no time") -> None:
    """One stored value of the session's lease row is no longer what this release writes: no read of the row is served."""
    with engine.begin() as connection:
        connection.exec_driver_sql(f"UPDATE session_operation_fences SET {DAMAGED_RECORDS[damage][0]} WHERE session_id = ?", (session_id,))


def _refuse_the_release_of(engine: Engine, session_id: str, *, how: str) -> None:
    """From here on the store refuses a release of this one row (``refused``), or leaves it out without a word (``skipped``)."""
    answer = "RAISE(ABORT, 'this release is refused')" if how == "refused" else "RAISE(IGNORE)"
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER refuse_the_release_of_one_session BEFORE UPDATE OF released_at ON session_operation_fences "
            f"WHEN NEW.released_at IS NOT NULL AND NEW.session_id = '{session_id}' BEGIN SELECT {answer}; END"
        )


@pytest.mark.parametrize(
    ("damage", "answer"),
    [
        *((damage, SessionOperationRecordDamagedError) for damage in DAMAGED_ENDED_ROWS),
        ("refused", IntegrityError),
        ("skipped", AuditIntegrityError),
    ],
)
def test_a_row_the_store_answers_with_an_error_is_left_and_every_other_row_is_released(
    engine: Engine, authority: Any, damage: str, answer: type[Exception]
) -> None:
    """One session's damage is that session's alone: its row cannot be read, its release is refused, or its release changes nothing."""
    sessions = [_session(engine) for _ in range(3)]
    for session_id in sessions:
        _hold(engine, session_id)
    damaged = sessions[1]
    if damage in DAMAGED_ENDED_ROWS:
        damage_the_record(engine, damaged, damage)
    else:
        _refuse_the_release_of(engine, damaged, how=damage)
    stored = _as_stored(engine, damaged)
    left: list[tuple[str, type[Exception]]] = []

    def row_is_left(session_id: str, error: Exception) -> bool:
        if damage in DAMAGED_ENDED_ROWS:
            # The class of the decoding error is kept as a value, and the error itself in the chain of causes.
            assert isinstance(error, SessionOperationRecordDamagedError)
            assert error.error_type == DAMAGED_ENDED_ROWS[damage][1]
            causes = {type(error.__cause__).__name__, type(error.__cause__.__cause__).__name__}
            assert error.error_type in causes
        left.append((session_id, type(error)))
        return True

    assert _step(authority, row_is_left=row_is_left) == 2
    assert left == [(damaged, answer)]
    assert _as_stored(engine, damaged) == stored
    assert [_row(engine, session_id)["released_at"] is not None for session_id in (sessions[0], sessions[2])] == [True, True]
    # The damage is still there: the next step meets it again and nothing else.
    assert _step(authority, row_is_left=row_is_left) == 0
    assert left == [(damaged, answer), (damaged, answer)]
    assert _as_stored(engine, damaged) == stored


def test_a_row_the_caller_does_not_leave_ends_the_step_with_its_error(engine: Engine, authority: Any) -> None:
    session_id = _session(engine)
    _hold(engine, session_id)
    damage_the_record(engine, session_id)
    asked: list[str] = []

    def row_is_left(session_id: str, _error: Exception) -> bool:
        asked.append(session_id)
        return False

    with pytest.raises(SessionOperationRecordDamagedError):
        _step(authority, row_is_left=row_is_left)
    assert asked == [session_id]


def test_the_step_names_each_row_that_is_still_this_servers_unreleased_run_lease_and_that_it_had_no_cause_to_release(
    engine: Engine, authority: Any
) -> None:
    """What the caller knows of a row it once had to leave holds while the row stays such a lease: held, live, or not run out."""
    names = ("ran out", "held", "live", "not run out", "refused", "released before", "another server", "another kind")
    session = {name: _session(engine) for name in names}
    for name in ("ran out", "live", "refused"):
        _hold(engine, session[name])
    held = _hold(engine, session["held"])
    _hold(engine, session["not run out"], ran_out=False)
    _hold(engine, session["released before"], released=True)
    _hold(engine, session["another server"], owner=_OTHER_SERVER)
    _hold(engine, session["another kind"], kind=SessionOperationKind.COMPOSE)
    run_id = _run(engine, session["live"])
    _refuse_the_release_of(engine, session["refused"], how="refused")
    stays: list[str] = []
    left: list[str] = []

    def row_is_left(session_id: str, _error: Exception) -> bool:
        left.append(session_id)
        return True

    assert _step(authority, held=frozenset({held}), live_run_ids=frozenset({run_id}), row_is_left=row_is_left, row_stays=stays.append) == 1
    assert sorted(stays) == sorted(session[name] for name in ("held", "live", "not run out"))
    assert left == [session["refused"]]
    assert _row(engine, session["ran out"])["released_at"] is not None


def test_an_error_of_the_library_at_the_rows_read_that_is_no_decoding_error_stays_what_it_is(engine: Engine, authority: Any) -> None:
    """Only a value that cannot be decoded is the record's damage. A statement the library refuses for another cause keeps its class."""
    session_id = _session(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("ALTER TABLE session_operation_fences RENAME COLUMN lease_token TO token_gone")
    with pytest.raises(OperationalError) as raised:
        authority.acquire(
            session_id=UUID(session_id), operation_kind=SessionOperationKind.EXECUTE, owner_instance_id=_SERVER, lease_seconds=30
        )
    assert not isinstance(raised.value, SessionOperationRecordDamagedError)
    assert sqlite_result_code(raised.value.orig) != sqlite3.SQLITE_OK


def _as_stored(engine: Engine, session_id: str) -> tuple[Any, ...]:
    """The row as the file holds it; a damaged value is read as bytes here and never decoded."""
    with engine.connect() as connection:
        return tuple(
            connection.exec_driver_sql(
                "SELECT operation_id, CAST(lease_token AS BLOB), operation_kind, CAST(owner_instance_id AS BLOB), operation_epoch, "
                "CAST(lease_expires_at AS BLOB), typeof(lease_expires_at), released_at FROM session_operation_fences WHERE session_id = ?",
                (session_id,),
            ).one()
        )


@contextmanager
def _statements(engine: Engine) -> Iterator[list[str]]:
    """Every statement the engine sends while the block runs."""
    sent: list[str] = []

    def note(_connection: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        sent.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", note)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", note)


def _is_the_list(statement: str) -> bool:
    return statement.startswith("SELECT") and "FROM session_operation_fences" in statement and "session_id =" not in statement


def test_the_list_of_ended_leases_does_not_depend_on_one_row_and_a_healthy_list_is_one_statement(engine: Engine, authority: Any) -> None:
    """One row whose token cannot be read must not keep every other row from its release, for ever. Whoever is held stays held."""
    healthy, damaged, held_one, live_one = (_session(engine) for _ in range(4))
    for session_id in (healthy, damaged, live_one):
        _hold(engine, session_id)
    held = _hold(engine, held_one)
    run_id = _run(engine, live_one)

    with _statements(engine) as sent:
        assert _step(authority, held=frozenset({held}), live_run_ids=frozenset({run_id})) == 2
    assert len([statement for statement in sent if _is_the_list(statement)]) == 1
    healthy_cost = len(sent)
    for session_id in (healthy, damaged):
        _hold(engine, session_id)

    damage_the_record(engine, damaged, "a token that is no UTF-8")
    stored = _as_stored(engine, damaged)
    left: list[tuple[str, str]] = []

    def row_is_left(session_id: str, error: Exception) -> bool:
        assert isinstance(error, SessionOperationRecordDamagedError)
        left.append((session_id, error.error_type))
        return True

    for nth in (1, 2):
        with _statements(engine) as sent:
            assert _step(authority, held=frozenset({held}), live_run_ids=frozenset({run_id}), row_is_left=row_is_left) == 1
        # The first list was answered with the damage; the second names the sessions only.
        assert len([statement for statement in sent if _is_the_list(statement)]) == 2
        assert left == [(damaged, "OperationalError")] * nth
        assert _row(engine, healthy)["released_at"] is not None
        _hold(engine, healthy)
    assert _as_stored(engine, damaged) == stored
    # What this process holds, and the session of a run that lives here, are kept where the list could not name the rows.
    assert _row(engine, held_one)["released_at"] is None and _row(engine, live_one)["released_at"] is None
    # With every row readable again the step costs what it did.
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE session_operation_fences SET lease_token = 'repaired' WHERE session_id = ?", (damaged,))
    with _statements(engine) as sent:
        assert _step(authority, held=frozenset({held}), live_run_ids=frozenset({run_id})) == 2
    assert len(sent) == healthy_cost


@pytest.mark.parametrize("damage", sorted(DAMAGED_RECORDS))
def test_a_lease_row_that_cannot_be_read_is_one_owned_error_for_every_operation_in_its_session(
    engine: Engine, authority: Any, damage: str
) -> None:
    """The damage is typed where the row is read. It is a relative of the conflict: that session cannot be worked on, and only that one.

    It is reported there too, once: whatever meets the record, a caller that passes over a busy session included, it is never silent.
    """
    session_id, other = _session(engine), _session(engine)
    context = authority.acquire(
        session_id=UUID(session_id), operation_kind=SessionOperationKind.EXECUTE, owner_instance_id=_SERVER, lease_seconds=30
    )
    damage_the_record(engine, session_id, damage)
    stored = _as_stored(engine, session_id)

    def acquire(kind: SessionOperationKind, where: str = session_id) -> Any:
        return authority.acquire(session_id=UUID(where), operation_kind=kind, owner_instance_id=_SERVER, lease_seconds=30)

    with capture_logs() as logs:
        for attempt in (
            lambda: acquire(SessionOperationKind.EXECUTE),
            lambda: acquire(SessionOperationKind.COMPOSE),
            lambda: authority.renew(context, lease_seconds=30),
            lambda: authority.release(context),
        ):
            with pytest.raises(SessionOperationRecordDamagedError) as raised:
                attempt()
            assert isinstance(raised.value, SessionOperationConflictError)
            assert (raised.value.session_id, raised.value.error_type) == (session_id, DAMAGED_RECORDS[damage][1])
            assert session_id not in str(raised.value)
            assert raised.value.session_of_ended_run_lease is None
    assert [(entry["event"], entry["log_level"], entry["session_id"], entry["error_type"]) for entry in logs] == [
        ("session_operation.lease_record_damaged", "warning", session_id, DAMAGED_RECORDS[damage][1])
    ]
    assert logs[0]["operator_action"] and "operation_id" not in logs[0]
    assert _as_stored(engine, session_id) == stored
    authority.release(acquire(SessionOperationKind.EXECUTE, other))


def test_a_sound_lease_row_is_read_as_it_is_while_held_and_after_its_release(engine: Engine, authority: Any) -> None:
    """Each value of an honest row is of the type this release writes: the read refuses nothing and says nothing."""
    session_id = _session(engine)
    with capture_logs() as logs:
        context = authority.acquire(
            session_id=UUID(session_id), operation_kind=SessionOperationKind.EXECUTE, owner_instance_id=_SERVER, lease_seconds=30
        )
        for held in (True, False):
            with engine.begin() as connection:
                read = authority._select_fence(connection, session_id=session_id)
            assert dict(read._mapping) == _row(engine, session_id)
            assert (read.released_at is None) is held
            if held:
                authority.release(context)
    assert logs == []


def _a_row_as_read(engine: Engine, **other: Any) -> Any:
    """A row with the lease table's columns, each value as this release writes it unless ``other`` names another."""
    written: dict[str, Any] = {
        "session_id": str(uuid4()),
        "operation_id": str(uuid4()),
        "lease_token": "token",
        "operation_kind": SessionOperationKind.EXECUTE.value,
        "owner_instance_id": _SERVER,
        "operation_epoch": 7,
        "lease_expires_at": datetime.now(UTC),
        "released_at": None,
    }
    values = {**written, **other}
    columns = [
        literal(value, type_=DateTime(timezone=True) if type(value) is datetime else None).label(name)
        if value is not None
        else null().label(name)
        for name, value in values.items()
    ]
    with engine.connect() as connection:
        return connection.execute(select(*columns)).one()


@pytest.mark.parametrize(
    ("column", "stored"),
    [
        ("session_id", 5),
        ("operation_id", b"no text"),
        ("lease_token", 5),
        ("operation_kind", 5),
        ("owner_instance_id", b"no text"),
        ("operation_epoch", "7"),
        ("operation_epoch", 1.5),
        ("lease_expires_at", "2026-12-24 09:00:00.000000"),
        ("released_at", "2026-12-24 09:00:00.000000"),
    ],
)
def test_the_read_refuses_each_value_of_another_type_than_this_release_writes(engine: Engine, column: str, stored: Any) -> None:
    """Nothing is converted: a text that would do as a number or as a time is as much another type as any other value."""
    row = _a_row_as_read(engine, **{column: stored})
    assert type(row._mapping[column]) is type(stored)
    with pytest.raises(TypeError, match="another type than this release writes"):
        _lease_row_as_written(row)


def test_a_data_error_of_this_store_is_no_damage_of_a_record(engine: Engine) -> None:
    """Only a PostgreSQL driver reports a stored time it cannot hand over in this class; here it keeps its own way."""
    error = DataError("SELECT 1", {}, sqlite3.DataError("planted"))
    assert _stored_value_is_undecodable(error, engine.dialect) is None


def test_the_read_hands_on_a_row_whose_values_are_as_written(engine: Engine) -> None:
    for released_at in (None, datetime.now(UTC)):
        row = _a_row_as_read(engine, released_at=released_at)
        assert _lease_row_as_written(row) is row
    assert _lease_row_as_written(None) is None


def test_an_error_of_this_process_beside_the_read_of_the_row_is_not_typed_as_damage(
    engine: Engine, authority: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the decoding of that one row is the record's damage. A fault of our own code around it keeps its class."""
    session_id = _session(engine)
    _hold(engine, session_id)
    for own_fault in (TypeError("our own"), ValueError("our own")):
        actual = authority._locked_transaction

        @contextmanager
        def faulty(_session_id: str, fault: Exception = own_fault) -> Iterator[Connection]:
            raise fault
            yield

        monkeypatch.setattr(authority, "_locked_transaction", faulty)
        try:
            with pytest.raises(type(own_fault)) as raised:
                authority.acquire(
                    session_id=UUID(session_id), operation_kind=SessionOperationKind.EXECUTE, owner_instance_id=_SERVER, lease_seconds=30
                )
            assert raised.value is own_fault
        finally:
            monkeypatch.setattr(authority, "_locked_transaction", actual)


def test_the_step_takes_only_what_it_is_given_exactly(engine: Engine, authority: Any) -> None:
    session_id = _session(engine)
    identity = _hold(engine, session_id)

    with pytest.raises(ValueError):
        _step(authority, owner_instance_id=" ")
    with pytest.raises(TypeError):
        _step(authority, held={identity})
    with pytest.raises(TypeError):
        _step(authority, held=frozenset({(identity.operation_id, identity.lease_token)}))
    with pytest.raises(TypeError):
        _step(authority, live_run_ids=frozenset({uuid4()}))
    assert _row(engine, session_id)["released_at"] is None
