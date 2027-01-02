"""One sequence spans all attempts of an effect, including independent open requests."""

import multiprocessing
import os
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from elspeth.contracts import CallType
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.sink_effects import SinkEffectAttemptAction, SinkEffectAttemptRequest, SinkEffectAttemptState
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.errors import LandscapeRecordError
from elspeth.core.landscape.schema import sink_effect_attempts_table
from elspeth.core.landscape.sink_effect_diagnostics import attempt_reference
from tests.fixtures.landscape import expire_sink_effect_lease, leader_coordination_token, make_factory, make_landscape_db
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


def _expected_id(request: SinkEffectAttemptRequest, ordinal: int) -> str:
    return stable_hash(
        {
            "schema": "sink-effect-attempt-v2",
            "effect_id": request.effect_id,
            "member_ordinal": request.member_ordinal,
            "generation": request.generation,
            "action": request.action.value,
            "request_hash": request.request_hash,
            "ordinal": ordinal,
        }
    )


def test_effect_numbers_span_members_and_bodies(db_factory) -> None:
    _db, factory = db_factory
    effect, _members, lease = _prepared(factory, count=2)
    first, other_member, other_body = _request(effect, lease), _request(effect, lease, member=1), _request(effect, lease, body="e")

    begun = {}
    for ordinal, request in enumerate((first, other_member, other_body)):
        begun[request] = _begin(factory, effect, request)
        assert begun[request].attempt_id == _expected_id(request, ordinal)
        assert begun[request].attempt_ordinal == ordinal
        assert _begin(factory, effect, request) == begun[request]
    assert len({attempt.attempt_id for attempt in begun.values()}) == 3

    _finish(factory, effect, begun[first])
    assert _begin(factory, effect, first).attempt_id == _expected_id(first, 3)
    assert _begin(factory, effect, other_member) == begun[other_member]
    assert len(factory.execution.sink_effects.get_attempts(effect.effect_id)) == 4


def test_each_member_and_body_keeps_its_open_intent(db_factory) -> None:
    _db, factory = db_factory
    effect, _, lease = _prepared(factory, count=2)
    requests = [_request(effect, lease, member=m, body=b) for m in (0, 1) for b in ("e", "f")]
    begun = {r: _begin(factory, effect, r) for r in requests}
    assert len({attempt.attempt_id for attempt in begun.values()}) == len(requests)
    for request in reversed(requests):
        assert _begin(factory, effect, request) == begun[request]


def test_an_open_intent_belongs_to_its_action_and_its_kind_of_call(db_factory) -> None:
    _db, factory = db_factory
    effect, _, lease = _prepared(factory, count=1)
    write = _request(effect, lease)
    begun = _begin(factory, effect, write)
    check = _begin(factory, effect, replace(write, action=SinkEffectAttemptAction.RECONCILE))
    assert (check.action, check.attempt_ordinal) == (SinkEffectAttemptAction.RECONCILE, 1)
    assert _begin(factory, effect, write) == begun
    with pytest.raises(LandscapeRecordError, match=f"{begun.attempt_id} is stored for another request"):
        _begin(factory, effect, replace(write, call_kind=CallType.HTTP))


def test_a_new_owner_never_gets_the_open_attempt_of_the_earlier_one(db_factory) -> None:
    db, factory = db_factory
    effect, _, lease = _prepared(factory, count=1)
    write = _request(effect, lease)
    left_open = _begin(factory, effect, write)
    expire_sink_effect_lease(db.engine, effect.effect_id)
    taken = factory.execution.sink_effects.takeover_expired(
        effect.effect_id, owner="later", ttl=timedelta(seconds=30), coordination_token=leader_coordination_token(factory, effect.run_id)
    )
    begun = _begin(factory, effect, replace(write, generation=taken.generation))
    assert (begun.attempt_ordinal, begun.generation) == (left_open.attempt_ordinal + 1, lease.generation + 1)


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

        assert _begin(factory, effect, request).attempt_id == _expected_id(request, finished)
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
    present = _begin(factory, effect, request)
    _finish(factory, effect, present)
    stored = select(sink_effect_attempts_table).where(_ATTEMPTS.attempt_id == present.attempt_id)
    with db.read_only_connection() as conn:
        row = conn.execute(stored).one()

    begun = _begin(factory, effect, request)

    assert begun.attempt_id == _expected_id(request, 2)
    with db.read_only_connection() as conn:
        assert conn.execute(stored).one() == row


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


@pytest.mark.parametrize("damage", ["older_open", "last", "older_closed", "malformed"])
def test_identity_is_checked_on_all_loaded_attempts(db_factory, damage: str) -> None:
    db, factory = db_factory
    effect, _, lease = _prepared(factory, count=1)
    request = _request(effect, lease)
    first = _begin(factory, effect, request)
    if damage == "older_closed":
        _finish(factory, effect, first)
    last = _begin(factory, effect, _request(effect, lease, body="e"))
    damaged = last if damage == "last" else first
    with db.write_connection() as conn:
        change = update(sink_effect_attempts_table).where(_ATTEMPTS.attempt_id == damaged.attempt_id)
        if damage == "last":
            conn.execute(change.values(attempt_ordinal=7))
        else:
            conn.execute(change.values(attempt_id="invalid" if damage == "malformed" else "0" * 64))
    with pytest.raises(LandscapeRecordError, match=f"of effect {effect.effect_id} is stored for another"):
        factory.execution.sink_effects.get_attempts(effect.effect_id)
    if damage != "older_closed":
        with pytest.raises(LandscapeRecordError):
            _begin(factory, effect, request)


def test_two_open_attempts_of_one_request_are_refused(db_factory) -> None:
    db, factory = db_factory
    effect, _, lease = _prepared(factory, count=1)
    request = _request(effect, lease)
    _begin(factory, effect, request)
    other = _begin(factory, effect, _request(effect, lease, body="e"))
    with db.write_connection() as conn:
        conn.execute(
            update(sink_effect_attempts_table)
            .where(_ATTEMPTS.attempt_id == other.attempt_id)
            .values(request_hash=request.request_hash, attempt_id=_expected_id(request, 1))
        )
    with pytest.raises(LandscapeRecordError, match="multiple open attempts"):
        _begin(factory, effect, request)


@pytest.mark.parametrize("history", ["other_requests", "same_request", "members", "open_members", "open_bodies"])
def test_the_attempts_of_other_requests_add_no_work(tmp_path: Path, history: str) -> None:
    steps = {}
    for earlier in (40, 800):
        db = LandscapeDB.from_url(f"sqlite:///{tmp_path}/{earlier}.db")
        try:
            factory = make_factory(db)
            effect, _, lease = _prepared(factory, count=earlier + 1 if history in {"members", "open_members"} else 1)
            factory.execution.sink_effects.heartbeat_lease(
                effect.effect_id,
                owner=lease.owner,
                generation=lease.generation,
                ttl=timedelta(hours=1),
                coordination_token=leader_coordination_token(factory, effect.run_id),
            )
            request = _request(effect, lease)
            for index in range(earlier):
                previous = request
                if history in {"members", "open_members"}:
                    previous = replace(request, member_ordinal=index + 1)
                elif history in {"other_requests", "open_bodies"}:
                    previous = replace(request, request_hash=f"{index:064x}")
                attempt = _begin(factory, effect, previous)
                if history == "members":
                    _return(factory, effect, attempt, replace(_commit_result(), accepted_ordinals=(index + 1,)))
                elif history in {"same_request", "other_requests"}:
                    _finish(factory, effect, attempt)
            steps[earlier] = sqlite_steps(db.engine, partial(_begin, factory, effect, request))
        finally:
            db.close()
    assert steps[40] == steps[800]
