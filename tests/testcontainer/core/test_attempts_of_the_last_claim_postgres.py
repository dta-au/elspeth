"""Replay and verify find the last claim of a row on PostgreSQL as well."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape import test_attempts_of_the_last_claim as claims

from elspeth.core.landscape.database import LandscapeDB
from elspeth.core.landscape.factory import RecorderFactory

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def factory() -> Iterator[RecorderFactory]:
    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB.from_url(url)
        try:
            yield claims._runs(db)
        finally:
            db.close()


@pytest.mark.timeout(120)
def test_postgres_matches_each_node_and_row_by_its_last_claim(factory: RecorderFactory) -> None:
    claims.scenario_each_node_and_each_row_has_its_own_last_claim(factory)


@pytest.mark.timeout(120)
def test_postgres_keeps_the_calls_behind_a_batch(factory: RecorderFactory) -> None:
    claims.scenario_a_first_claim_behind_a_batch_is_not_superseded(factory)


@pytest.mark.timeout(120)
def test_postgres_refuses_a_claim_that_began_after_its_attempt(factory: RecorderFactory) -> None:
    for claim_first in (-1, 2):
        claims.scenario_the_store_refuses_a_claim_that_began_after_its_attempt(factory, claim_first)


@pytest.mark.timeout(120)
def test_postgres_repeats_the_last_starts_check_of_a_service(factory: RecorderFactory) -> None:
    claims.scenario_only_the_last_starts_check_of_a_service_is_repeated(factory, ["completed", "failed", "completed"])
