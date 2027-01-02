"""The steps of one leader transaction share its fence, and each still refuses a caller that has none.

Recording a source row fenced the leader three times in one transaction: at
its start, before the row and before the source state. The checks run on any
Landscape database; the PostgreSQL twin is
``tests/testcontainer/core/test_leader_fence_once_postgres.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace

import pytest
from sqlalchemy import Connection, select, update
from sqlalchemy.exc import OperationalError

from elspeth.contracts.coordination import DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, CoordinationToken
from elspeth.contracts.errors import RunLeadershipLostError
from elspeth.contracts.scheduler import SourceIngestSpec
from elspeth.core.landscape import run_coordination_repository as coordination
from elspeth.core.landscape.database import LandscapeDB, begin_write
from elspeth.core.landscape.lease_deadlines import has_issued_deadline
from elspeth.core.landscape.run_coordination_repository import fenced_leader_transaction
from elspeth.core.landscape.schema import node_states_table, rows_table, run_coordination_events_table, run_coordination_table
from tests.fixtures.landscape import RecorderSetup, make_landscape_db, make_recorder_with_run, recorded_read_ordinal

type Step = Callable[[Connection, CoordinationToken], object]


def _setup(db: LandscapeDB, run_id: str = "run-fence") -> RecorderSetup:
    return make_recorder_with_run(db=db, run_id=run_id)


def _source(setup: RecorderSetup) -> SourceIngestSpec:
    return SourceIngestSpec(
        source_read_ordinal=recorded_read_ordinal(),
        source_node_id=setup.source_node_id,
        row_index=0,
        source_row_index=0,
        ingest_sequence=0,
        row_id=f"row-{setup.run_id}",
        token_id=f"token-{setup.run_id}",
        data={"id": 1},
    )


def _steps(setup: RecorderSetup) -> tuple[Step, Step]:
    """The two steps that composed into the ingest transaction with a fence of their own."""
    source = _source(setup)
    prepared = setup.factory.data_flow.prepare_source_row(coordination_token=setup.coordination_token, source=source)

    def row(conn: Connection, token: CoordinationToken) -> object:
        return setup.factory.data_flow.insert_row_with_token_on(conn, coordination_token=token, prepared=prepared)

    def state(conn: Connection, token: CoordinationToken) -> object:
        return setup.factory.execution.record_completed_node_state_on(
            conn,
            coordination_token=token,
            token_id=source.token_id,
            node_id=source.source_node_id,
            step_index=0,
            input_data=source.data,
            output_data=source.data,
            duration_ms=0,
        )

    return row, state


def _written(db: LandscapeDB) -> tuple[int, int]:
    with db.read_only_connection() as conn:
        return len(conn.execute(select(rows_table)).all()), len(conn.execute(select(node_states_table)).all())


def _depose(conn: Connection, run_id: str) -> None:
    seat = run_coordination_table
    conn.execute(update(seat).where(seat.c.run_id == run_id).values(leader_epoch=seat.c.leader_epoch + 1))


@contextmanager
def _counting_fences(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    fences: list[str] = []
    fence = coordination.verify_and_extend_leader_fence

    def counting(conn: Connection, *, token: CoordinationToken, window_seconds: float, verb: str) -> None:
        fences.append(verb)
        fence(conn, token=token, window_seconds=window_seconds, verb=verb)

    with monkeypatch.context() as patched:
        patched.setattr(coordination, "verify_and_extend_leader_fence", counting)
        yield fences


def _leading(setup: RecorderSetup):
    return fenced_leader_transaction(
        setup.db.engine, token=setup.coordination_token, window_seconds=DEFAULT_RUN_LIVENESS_WINDOW_SECONDS, verb="test"
    )


def check_the_steps_of_a_fenced_transaction_share_its_fence(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    setup = _setup(db)
    row, state = _steps(setup)
    with _counting_fences(monkeypatch) as fences, _leading(setup) as conn:
        row(conn, setup.coordination_token)
        state(conn, setup.coordination_token)
    assert fences == ["test"]
    assert _written(db) == (1, 1)


def check_each_step_of_a_bare_transaction_takes_its_own_fence(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    setup = _setup(db)
    row, state = _steps(setup)
    with _counting_fences(monkeypatch) as fences, begin_write(db.engine) as conn:
        row(conn, setup.coordination_token)
        assert has_issued_deadline(conn, key=coordination._leader_deadline_key(setup.coordination_token))
        state(conn, setup.coordination_token)
    # Nothing renews the seat at the end of this transaction, so the fence of one step does not serve the next.
    assert fences == ["insert_row_with_token_on", "record_completed_node_state_on"]
    # A fence does not outlive its transaction: a leader deposed since is refused by the next one.
    with db.write_connection() as conn:
        _depose(conn, setup.run_id)
    for step in (row, state):
        with pytest.raises(RunLeadershipLostError), begin_write(db.engine) as conn:
            step(conn, setup.coordination_token)
    assert _written(db) == (1, 1)


def check_the_fence_of_one_token_does_not_serve_another(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    setup, other = _setup(db), _setup(db, "run-other")
    row, state = _steps(setup)
    other_epoch = replace(setup.coordination_token, leader_epoch=setup.coordination_token.leader_epoch + 1)
    stranger = replace(setup.coordination_token, worker_id="stranger")
    for token in (other_epoch, stranger):
        for step in (row, state):
            with pytest.raises(RunLeadershipLostError), _leading(setup) as conn:
                step(conn, token)
            # The leader of another run in the same transaction fences this run for itself.
            with pytest.raises(RunLeadershipLostError), _leading(other) as conn:
                step(conn, token)
    assert _written(db) == (0, 0)
    with _counting_fences(monkeypatch) as fences, _leading(other) as conn:
        row(conn, setup.coordination_token)
    assert fences == ["test", "insert_row_with_token_on"]
    assert _written(db) == (1, 0)


def check_a_seat_that_changes_after_the_fence_ends_the_transaction(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    """The next step refuses a change that is seen, and the renewal at the end every other one."""
    del monkeypatch
    setup = _setup(db)
    row, state = _steps(setup)
    unseen = f"UPDATE run_coordination SET leader_epoch = leader_epoch + 1 WHERE run_id = '{setup.run_id}'"
    changes: list[tuple[Callable[[Connection], object], bool, str]] = [
        (lambda conn: _depose(conn, setup.run_id), True, "record_completed_node_state_on"),
        (lambda conn: conn.exec_driver_sql(unseen), True, "test"),
        (lambda conn: _depose(conn, setup.run_id), False, "test"),
        (lambda conn: conn.exec_driver_sql(unseen), False, "test"),
    ]
    for change, between, refused_by in changes:
        with pytest.raises(RunLeadershipLostError) as refused, _leading(setup) as conn:
            row(conn, setup.coordination_token)
            if between:
                change(conn)
            state(conn, setup.coordination_token)
            if not between:
                change(conn)
        assert refused.value.verb == refused_by
        assert _written(db) == (0, 0)
    with db.read_only_connection() as conn:
        events = run_coordination_events_table.c
        refusals = conn.execute(select(events.run_id).where(events.event_type == "fence_refusal")).all()
    assert len(refusals) == len(changes)


def check_a_seat_that_changes_between_the_steps_of_a_bare_transaction_refuses_the_next(
    db: LandscapeDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    del monkeypatch
    setup = _setup(db)
    row, state = _steps(setup)
    unseen = f"UPDATE run_coordination SET leader_epoch = leader_epoch + 1 WHERE run_id = '{setup.run_id}'"
    changes: tuple[Callable[[Connection], object], ...] = (
        lambda conn: _depose(conn, setup.run_id),
        lambda conn: conn.exec_driver_sql(unseen),
    )
    for change in changes:
        with pytest.raises(RunLeadershipLostError) as refused, begin_write(db.engine) as conn:
            row(conn, setup.coordination_token)
            change(conn)
            state(conn, setup.coordination_token)
        assert refused.value.verb == "record_completed_node_state_on"
        assert _written(db) == (0, 0)


def check_each_step_after_a_rolled_back_savepoint_takes_its_own_fence(db: LandscapeDB, monkeypatch: pytest.MonkeyPatch) -> None:
    setup = _setup(db)
    row, state = _steps(setup)
    with _counting_fences(monkeypatch) as fences, _leading(setup) as conn:
        savepoint = conn.begin_nested()
        conn.execute(select(rows_table))
        savepoint.rollback()
        row(conn, setup.coordination_token)
        state(conn, setup.coordination_token)
    assert fences == ["test", "insert_row_with_token_on", "record_completed_node_state_on"]
    assert _written(db) == (1, 1)


CHECKS = [
    check_the_steps_of_a_fenced_transaction_share_its_fence,
    check_each_step_of_a_bare_transaction_takes_its_own_fence,
    check_a_seat_that_changes_between_the_steps_of_a_bare_transaction_refuses_the_next,
    check_the_fence_of_one_token_does_not_serve_another,
    check_a_seat_that_changes_after_the_fence_ends_the_transaction,
    check_each_step_after_a_rolled_back_savepoint_takes_its_own_fence,
]


def check_no_other_connection_can_take_the_seat_between_the_fence_and_the_commit(setup: RecorderSetup, take: Callable[[], None]) -> None:
    """``take`` tries to change the seat from another connection and gives up after a short wait."""
    row, state = _steps(setup)
    with _leading(setup) as conn:
        for step in (row, state):
            step(conn, setup.coordination_token)
            with pytest.raises(OperationalError):
                take()
    assert _written(setup.db) == (1, 1)
    # Control: the same change goes through once the transaction has ended.
    take()
    with pytest.raises(RunLeadershipLostError), _leading(setup):
        pass


@pytest.mark.parametrize("check", CHECKS, ids=lambda check: check.__name__.removeprefix("check_"))
def test_leader_fence_once(check: Callable[[LandscapeDB, pytest.MonkeyPatch], None], monkeypatch: pytest.MonkeyPatch) -> None:
    check(make_landscape_db(), monkeypatch)


def test_no_other_connection_can_take_the_seat(tmp_path) -> None:
    url = f"sqlite:///{tmp_path / 'audit.db'}"
    with LandscapeDB(url) as db, LandscapeDB(url) as second:
        setup = _setup(db)

        def take() -> None:
            with begin_write(second.engine, sqlite_busy_timeout_ms=lambda: 50) as conn:
                _depose(conn, setup.run_id)

        check_no_other_connection_can_take_the_seat_between_the_fence_and_the_commit(setup, take)
