"""What counts as a run getting further between two leaderships, read from a real audit schema."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, select

from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.enums import TerminalOutcome, TerminalPath
from elspeth.core.landscape.database import Tier1Engine
from elspeth.core.landscape.scheduler_repository import TokenSchedulerRepository
from elspeth.core.landscape.schema import run_coordination_events_table, scheduler_events_table, token_outcomes_table
from elspeth.web.execution.recovery import _advanced_in_the_last_leaderships
from tests.unit.core.landscape.test_scheduler_barrier_blocked_at import _enqueue_and_block, _make_scheduler_engine, _seed_run

RUN = "run-1"
HOUR = timedelta(hours=1)


@pytest.fixture
def now() -> datetime:
    return datetime.now(UTC)


@pytest.fixture
def engine(now: datetime) -> Tier1Engine:
    engine = _make_scheduler_engine()
    _seed_run(engine, run_id=RUN, tokens=[("row-1", "token-1", 0)], now=now - 2 * HOUR)
    return engine


def _payload(now: datetime) -> str:
    return _seed_run(_make_scheduler_engine(), run_id=RUN, tokens=[], now=now)


def _took_the_seat(engine: Tier1Engine, *moments: datetime) -> None:
    with engine.begin() as connection:
        for moment in moments:
            connection.execute(
                insert(run_coordination_events_table).values(
                    event_id=f"acquire-{moment.isoformat()}",
                    run_id=RUN,
                    event_type="leader_acquire",
                    worker_id="w",
                    leader_epoch=1,
                    recorded_at=moment,
                )
            )


def _advanced(engine: Tier1Engine, leaderships: int = 1) -> bool:
    with engine.connect() as connection:
        return _advanced_in_the_last_leaderships(connection, RUN, leaderships)


def _hold_for_a_batch(engine: Tier1Engine, now: datetime) -> None:
    _enqueue_and_block(
        TokenSchedulerRepository(engine),
        run_id=RUN,
        token_id="token-1",
        row_id="row-1",
        ingest_sequence=0,
        payload=_payload(now),
        queue_key=None,
        barrier_key="batch",
    )


def test_a_row_that_arrives_at_its_batch_is_an_advance_and_the_same_arrival_again_is_not(engine: Tier1Engine, now: datetime) -> None:
    _took_the_seat(engine, now - HOUR)
    _hold_for_a_batch(engine, now)
    assert _advanced(engine) is True

    _took_the_seat(engine, now + HOUR)
    assert _advanced(engine) is False
    with engine.begin() as connection:
        arrival = connection.execute(select(scheduler_events_table).where(scheduler_events_table.c.to_status == "blocked")).one()
        again = {**arrival._mapping, "recorded_at": now + 2 * HOUR, "event_id": "again", "work_item_id": "another attempt"}
        del again["seq"]
        connection.execute(insert(scheduler_events_table).values(**again))
    assert _advanced(engine) is False


def test_work_that_was_only_started_is_no_advance(engine: Tier1Engine, now: datetime) -> None:
    _took_the_seat(engine, now - HOUR)
    repository, worker = TokenSchedulerRepository(engine), WorkerMembershipToken(run_id=RUN, worker_id=f"{RUN}:w1")
    repository.enqueue_ready(
        member_token=worker,
        token_id="token-1",
        row_id="row-1",
        node_id="normalize",
        step_index=1,
        ingest_sequence=0,
        row_payload_json=_payload(now),
    )
    assert repository.claim_ready(member_token=worker, lease_owner=worker.worker_id, lease_seconds=30) is not None
    assert _advanced(engine) is False


@pytest.mark.parametrize(("completed", "advances"), [(1, True), (0, False)], ids=["final", "not final"])
def test_only_a_final_outcome_is_an_advance(engine: Tier1Engine, now: datetime, completed: int, advances: bool) -> None:
    _took_the_seat(engine, now)
    with engine.begin() as connection:
        connection.execute(
            insert(token_outcomes_table).values(
                outcome_id="outcome",
                run_id=RUN,
                token_id="token-1",
                outcome=TerminalOutcome.SUCCESS.value if completed else None,
                path=(TerminalPath.FILTER_DROPPED if completed else TerminalPath.BUFFERED).value,
                completed=completed,
                recorded_at=now + HOUR,
            )
        )
    assert _advanced(engine) is advances


def test_an_advance_in_the_same_moment_as_the_leadership_is_not_counted(engine: Tier1Engine, now: datetime) -> None:
    _hold_for_a_batch(engine, now)
    with engine.connect() as connection:
        arrived = connection.execute(
            select(scheduler_events_table.c.recorded_at).where(scheduler_events_table.c.to_status == "blocked")
        ).scalar_one()
    _took_the_seat(engine, arrived)
    assert _advanced(engine) is False


def test_the_window_is_counted_in_leaderships(engine: Tier1Engine, now: datetime) -> None:
    _took_the_seat(engine, now - HOUR, now + HOUR, now + 2 * HOUR)
    _hold_for_a_batch(engine, now)
    assert [_advanced(engine, leaderships) for leaderships in (1, 2, 3)] == [False, False, True]
    assert _advanced(engine, 4) is True, "all of the run's history lies within more leaderships than it has had"
