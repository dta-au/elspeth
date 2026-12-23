"""The first step of a run recovery pass, at the store: a server's own run leases that ran out are released, and nothing else is.

A run's lease row that ran out stays in the store as its server's when the
release got no answer in time, and when the process that held it was killed and
a new one took its instance id. The step releases exactly such a row. What is
in the way of it afterwards goes on by the rules as they stand.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import Connection, Engine, event, insert, select, update
from sqlalchemy.exc import IntegrityError
from tests.helpers.session_fences import seed_session_operation_fence
from tests.unit.web.conftest import _make_session

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.coordination.repository import OperationIdentity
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


def _step(authority: SQLiteLocalSessionOperationAuthority, **given: Any) -> int:
    """One step. ``held`` is given here as the set that the process names when it is asked."""
    request: dict[str, Any] = {
        "owner_instance_id": _SERVER,
        "held": frozenset(),
        "live_run_ids": frozenset(),
        "row_is_left": _no_row_is_left,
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
            owner_instance_id=_SERVER, held=lambda: frozenset(opened), live_run_ids=frozenset(), row_is_left=_no_row_is_left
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


def damage_the_deadline(engine: Engine, session_id: str) -> None:
    """The row's deadline is no time any more: no read of the row is served."""
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE session_operation_fences SET lease_expires_at = 'no time' WHERE session_id = ?", (session_id,))


def _refuse_the_release_of(engine: Engine, session_id: str, *, how: str) -> None:
    """From here on the store refuses a release of this one row (``refused``), or leaves it out without a word (``skipped``)."""
    answer = "RAISE(ABORT, 'this release is refused')" if how == "refused" else "RAISE(IGNORE)"
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER refuse_the_release_of_one_session BEFORE UPDATE OF released_at ON session_operation_fences "
            f"WHEN NEW.released_at IS NOT NULL AND NEW.session_id = '{session_id}' BEGIN SELECT {answer}; END"
        )


def _as_stored(engine: Engine, session_id: str) -> tuple[Any, ...]:
    """The row as the file holds it; a damaged value is not read as a time here."""
    with engine.connect() as connection:
        return tuple(connection.exec_driver_sql("SELECT * FROM session_operation_fences WHERE session_id = ?", (session_id,)).one())


@pytest.mark.parametrize(
    ("damage", "answer"),
    [("deadline", ValueError), ("refused", IntegrityError), ("skipped", AuditIntegrityError)],
)
def test_a_row_the_store_answers_with_an_error_is_left_and_every_other_row_is_released(
    engine: Engine, authority: Any, damage: str, answer: type[Exception]
) -> None:
    """One session's damage is that session's alone: its read fails, its release is refused, or its release changes nothing."""
    sessions = [_session(engine) for _ in range(3)]
    for session_id in sessions:
        _hold(engine, session_id)
    damaged = sessions[1]
    if damage == "deadline":
        damage_the_deadline(engine, damaged)
    else:
        _refuse_the_release_of(engine, damaged, how=damage)
    stored = _as_stored(engine, damaged)
    left: list[tuple[str, type[Exception]]] = []

    def row_is_left(session_id: str, error: Exception) -> bool:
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
    damage_the_deadline(engine, session_id)
    asked: list[str] = []

    def row_is_left(session_id: str, _error: Exception) -> bool:
        asked.append(session_id)
        return False

    with pytest.raises(ValueError, match="isoformat"):
        _step(authority, row_is_left=row_is_left)
    assert asked == [session_id]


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
