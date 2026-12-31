"""An attempt at a write is numbered among the attempts of the same request."""

import multiprocessing
import os
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert, select, update

from elspeth.contracts import CallType
from elspeth.contracts.sink_effects import SinkEffectAttemptAction, SinkEffectAttemptRequest, SinkEffectAttemptState
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.execution.sink_effect_lifecycle import _attempt_id
from elspeth.core.landscape.schema import sink_effect_attempts_table
from elspeth.core.landscape.sink_effect_diagnostics import attempt_reference
from tests.fixtures.landscape import leader_coordination_token, make_factory, make_landscape_db
from tests.helpers.sqlite_steps import sqlite_steps
from tests.unit.core.landscape.test_sink_effect_finalization import _prepared
from tests.unit.core.landscape.test_sink_effect_lifecycle_integrity import _commit_result, _return

_ATTEMPTS = sink_effect_attempts_table.c


@pytest.fixture
def db_factory():
    db = make_landscape_db()
    try:
        yield db, make_factory(db)
    finally:
        db.close()


def _request(effect: Any, lease: Any, *, member: int = 0, body: str = "f") -> SinkEffectAttemptRequest:
    return SinkEffectAttemptRequest(
        effect_id=effect.effect_id,
        member_ordinal=member,
        generation=lease.generation,
        action=SinkEffectAttemptAction.COMMIT,
        call_kind=CallType.FILESYSTEM,
        request_hash=body * 64,
    )


def _begin(factory: Any, effect: Any, request: SinkEffectAttemptRequest) -> Any:
    return factory.execution.sink_effects.begin_attempt(request, coordination_token=leader_coordination_token(factory, effect.run_id))


def _finish(factory: Any, effect: Any, attempt: Any) -> None:
    _return(factory, effect, attempt, _commit_result())


def _add_finished(db: LandscapeDB, attempt_id: str, number: int) -> None:
    """Copy a finished attempt ``number`` times, as other requests of the same write."""
    with db.engine.begin() as conn:
        row = dict(conn.execute(select(sink_effect_attempts_table).where(_ATTEMPTS.attempt_id == attempt_id)).mappings().one())
        conn.execute(
            insert(sink_effect_attempts_table), [row | {"attempt_id": f"{i:064x}", "request_hash": f"{i:064x}"} for i in range(number)]
        )


def test_each_request_counts_its_own_attempts(db_factory) -> None:
    _db, factory = db_factory
    effect, _members, lease = _prepared(factory, count=2)
    first, other_member, other_body = _request(effect, lease), _request(effect, lease, member=1), _request(effect, lease, body="e")

    begun = {}
    for request in (first, other_member, other_body):
        begun[request] = _begin(factory, effect, request)
        assert begun[request].attempt_id == _attempt_id(request, ordinal=0)
        assert _begin(factory, effect, request) == begun[request]
    assert len({attempt.attempt_id for attempt in begun.values()}) == 3

    _finish(factory, effect, begun[first])
    assert _begin(factory, effect, first).attempt_id == _attempt_id(first, ordinal=1)
    assert _begin(factory, effect, other_member) == begun[other_member]
    assert len(factory.execution.sink_effects.get_attempts(effect.effect_id)) == 4


def test_the_last_lost_write_is_the_one_in_doubt(db_factory) -> None:
    """A write is only tried again after a check found the earlier one absent."""
    _db, factory = db_factory
    effect, _members, lease = _prepared(factory, count=1)
    effects = factory.execution.sink_effects
    lost = []
    for _ in range(2):
        attempt = _begin(factory, effect, _request(effect, lease))
        effects.mark_response_lost(attempt.attempt_id, coordination_token=leader_coordination_token(factory, effect.run_id))
        lost.append(attempt.attempt_id)
    history = effects.get_attempts(effect.effect_id)
    assert [attempt.attempt_id for attempt in history] == lost
    assert attempt_reference(history, "check") == f"affected write attempt {lost[1]}"


def _begin_and_die(path: str, request: SinkEffectAttemptRequest, finished: int, leaves_open: bool) -> None:
    """Finish ``finished`` attempts and die right after the last result, or with one more begun."""
    factory = make_factory(LandscapeDB.from_url(f"sqlite:///{path}"))
    effect = factory.execution.sink_effects.get_effect(request.effect_id)
    assert effect is not None
    for _ in range(finished):
        _finish(factory, effect, _begin(factory, effect, request))
    if leaves_open:
        _begin(factory, effect, request)
    os._exit(9)


@pytest.mark.parametrize(
    ("finished", "leaves_open"),
    [(0, True), (1, False), (2, False), (1, True)],
    ids=["one-open", "one-finished", "two-finished", "one-finished-and-one-open"],
)
def test_the_number_after_a_killed_process(tmp_path: Path, finished: int, leaves_open: bool) -> None:
    path = tmp_path / "audit.db"
    db = LandscapeDB.from_url(f"sqlite:///{path}")
    try:
        factory = make_factory(db)
        effect, _members, lease = _prepared(factory, count=1)
        request = _request(effect, lease)
        worker = multiprocessing.get_context("spawn").Process(target=_begin_and_die, args=(str(path), request, finished, leaves_open))
        worker.start()
        worker.join()
        assert worker.exitcode == 9

        assert _begin(factory, effect, request).attempt_id == _attempt_id(request, ordinal=finished)
        attempts = factory.execution.sink_effects.get_attempts(effect.effect_id)
        assert len(attempts) == finished + 1
        assert [attempt.state for attempt in attempts].count(SinkEffectAttemptState.INTENT) == 1
    finally:
        db.close()


def test_an_attempt_stored_under_the_next_number_is_never_used_again(db_factory) -> None:
    """A finished attempt keeps its record; the write gets a number of its own."""
    db, factory = db_factory
    effect, _members, lease = _prepared(factory, count=1)
    request = _request(effect, lease)
    _finish(factory, effect, _begin(factory, effect, request))
    present = _attempt_id(request, ordinal=1)
    with db.engine.begin() as conn:
        row = dict(conn.execute(select(sink_effect_attempts_table)).mappings().one())
        conn.execute(insert(sink_effect_attempts_table).values(row | {"attempt_id": present}))

    begun = _begin(factory, effect, request)

    assert begun.attempt_id == _attempt_id(request, ordinal=2)
    with db.read_only_connection() as conn:
        assert dict(conn.execute(select(sink_effect_attempts_table).where(_ATTEMPTS.attempt_id == present)).mappings().one()) == row | {
            "attempt_id": present
        }


@pytest.mark.parametrize("state", ["open", "finished"])
@pytest.mark.parametrize("change", [{"member_ordinal": 1}, {"request_hash": "e" * 64}, {"generation": 7}, {"action": "reconcile"}], ids=str)
def test_an_id_that_holds_another_request_is_refused(db_factory, state: str, change: dict[str, object]) -> None:
    db, factory = db_factory
    effect, _members, lease = _prepared(factory, count=2)
    request = _request(effect, lease)
    begun = _begin(factory, effect, request)
    if state == "finished":
        _finish(factory, effect, begun)
    with db.engine.begin() as conn:
        conn.execute(update(sink_effect_attempts_table).values(change))
        before = conn.execute(select(sink_effect_attempts_table)).all()

    with pytest.raises(LandscapeRecordError, match="is stored for another request"):
        _begin(factory, effect, request)

    with db.read_only_connection() as conn:
        assert conn.execute(select(sink_effect_attempts_table)).all() == before


def test_the_attempts_of_other_requests_add_no_work(tmp_path: Path) -> None:
    steps = {}
    for earlier in (40, 800):
        db = LandscapeDB.from_url(f"sqlite:///{tmp_path}/{earlier}.db")
        try:
            factory = make_factory(db)
            effect, _members, lease = _prepared(factory, count=1)
            first = _begin(factory, effect, _request(effect, lease, body="e"))
            _finish(factory, effect, first)
            _add_finished(db, first.attempt_id, earlier)
            steps[earlier] = sqlite_steps(db.engine, partial(_begin, factory, effect, _request(effect, lease)))
        finally:
            db.close()
    assert steps[40] == steps[800]
