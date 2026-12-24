"""PostgreSQL proof: a worker that lost its authority writes no outcome, loss or requeue.

The scenarios are those of
``tests/unit/core/landscape/test_claim_writes_after_lost_authority.py``, with
the same recorded order of statements.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_claim_writes_after_lost_authority import (
    CLOSES,
    LOST,
    scenario_held_claim_is_proven_before_its_writes,
    scenario_lost_claim_writes_nothing,
    scenario_one_missing_loss_refuses_the_close,
    scenario_requeue_needs_the_seat,
)

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def db() -> Iterator[LandscapeDB]:
    with postgres_test_target(driver="psycopg") as url:
        landscape = LandscapeDB.from_url(url)
        try:
            assert landscape.engine.dialect.name == "postgresql"
            yield landscape
        finally:
            landscape.close()


@pytest.mark.parametrize("how", LOST)
@pytest.mark.parametrize("write", ["outcome", *CLOSES])
def test_a_worker_that_lost_its_claim_writes_nothing_on_postgres(db: LandscapeDB, write: str, how: str) -> None:
    scenario_lost_claim_writes_nothing(write, how, db=db)


@pytest.mark.parametrize("leader", [False, True], ids=["follower", "leader"])
@pytest.mark.parametrize("write", CLOSES)
def test_a_claim_is_proven_before_its_outcome_and_losses_on_postgres(db: LandscapeDB, write: str, leader: bool) -> None:
    scenario_held_claim_is_proven_before_its_writes(write, leader=leader, db=db)


@pytest.mark.parametrize("missing", [0, 2, 4])
def test_a_close_is_refused_when_one_of_its_losses_is_missing_on_postgres(db: LandscapeDB, missing: int) -> None:
    scenario_one_missing_loss_refuses_the_close(missing, db=db)


@pytest.mark.parametrize("taken_over", [False, True], ids=["seat-held", "seat-taken-over"])
def test_failed_work_is_given_back_only_with_the_seat_on_postgres(db: LandscapeDB, taken_over: bool) -> None:
    scenario_requeue_needs_the_seat(taken_over, db=db)
