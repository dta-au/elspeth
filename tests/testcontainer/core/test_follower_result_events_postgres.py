"""PostgreSQL proof: the reader of follower results follows an item's recovery chain.

The rule is one statement with correlated subqueries inside a ``CASE`` and a
comparison with a context built by string concatenation, which PostgreSQL
types more strictly than SQLite. The scenarios are those of
``tests/unit/engine/test_follower_result_events.py``.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.engine.test_follower_result_events import (
    _DROPPED,
    _NEIGHBOUR_EVENTS,
    _NEIGHBOUR_TIMES,
    _TWO_CLAIMS,
    _claim,
    _claim_again,
    _enqueue_elsewhere,
    _fail,
    _finish,
    _read,
    _reclaim,
    scenario_events_of_another_token_prove_nothing,
    scenario_many_items_end_on_an_error,
)

from elspeth.contracts.errors import AuditIntegrityError
from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.schema import scheduler_events_table

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def db() -> Iterator[LandscapeDB]:
    with postgres_test_target(driver="psycopg") as url:
        landscape = LandscapeDB.from_url(url)
        try:
            yield landscape
        finally:
            landscape.close()


@pytest.mark.parametrize(("recoveries", "written_by"), [(0, 1), (1, 1), (2, 2)])
def test_an_error_after_the_outcome_counts_it_once_on_postgres(db: LandscapeDB, recoveries: int, written_by: int) -> None:
    setup, member, claim, _ = _claim(db=db)
    for attempt in range(1, recoveries + 2):
        if attempt > 1:
            claim = _reclaim(setup, member, claim)
        if attempt == written_by:
            _finish(setup, member, claim)
    _fail(setup, member, claim)
    assert _read(setup) == (_DROPPED,)


@pytest.mark.parametrize("count", [6, 780], ids=["two-of-each", "more-than-one-read-of-each"])
def test_many_items_that_end_on_an_error_count_once_each_on_postgres(db: LandscapeDB, count: int) -> None:
    scenario_many_items_end_on_an_error(count, db=db)


@pytest.mark.parametrize("time", _NEIGHBOUR_TIMES)
@pytest.mark.parametrize("event", _NEIGHBOUR_EVENTS)
@pytest.mark.parametrize("claims", _TWO_CLAIMS)
def test_events_of_another_token_prove_nothing_on_postgres(db: LandscapeDB, claims: str, event: str, time: str) -> None:
    scenario_events_of_another_token_prove_nothing(claims, event, time, db=db)


def test_a_missing_recovery_is_refused_on_postgres(db: LandscapeDB) -> None:
    setup, member, claim, _ = _claim(db=db)
    _finish(setup, member, claim)
    claim = _reclaim(setup, member, claim)
    _fail(setup, member, claim)
    events = scheduler_events_table
    with setup.db.write_connection() as conn:
        assert conn.execute(events.delete().where(events.c.event_type == "recover_expired_lease")).rowcount == 1
    with pytest.raises(AuditIntegrityError, match="Unproven follower retry"):
        _read(setup)


def test_an_outcome_from_another_work_item_is_refused_on_postgres(db: LandscapeDB) -> None:
    setup, member, claim, _ = _claim(db=db)
    _enqueue_elsewhere(setup, claim)
    _finish(setup, member, _claim_again(setup, member))
    _fail(setup, member, claim)
    with pytest.raises(AuditIntegrityError, match="Unproven follower retry"):
        _read(setup)
