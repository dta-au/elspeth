"""Source intake on PostgreSQL."""

from __future__ import annotations

import pytest
from tests.e2e.recovery.test_source_intake_atomicity import (
    CONTRACT_STOPS,
    FAILURE_STOPS,
    check_contract_death,
    check_failure_death,
    check_intake_transactions,
)
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_leader_fence_stale_token import SUCCESS_STAMPS, check_unfinished_source

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


@pytest.mark.parametrize("fact", ["stamp", "failure", "contract"])
def test_intake_transactions_on_postgres(fact: str) -> None:
    with postgres_test_target(driver="psycopg") as url:
        check_intake_transactions(url, fact)


@pytest.mark.parametrize("stop", FAILURE_STOPS)
def test_failed_source_is_one_fact_on_postgres(stop: str) -> None:
    with postgres_test_target(driver="psycopg") as url:
        check_failure_death(url, stop)


@pytest.mark.parametrize("stop", CONTRACT_STOPS)
@pytest.mark.parametrize("replay,preloaded", [(False, False), (True, False), (True, True)])
def test_first_source_contract_is_one_fact_on_postgres(stop: str, replay: bool, preloaded: bool) -> None:
    with postgres_test_target(driver="psycopg") as url:
        check_contract_death(url, stop, replay, preloaded)


def test_unfinished_source_refuses_success_on_postgres() -> None:
    with postgres_test_target(driver="psycopg") as url:
        db = LandscapeDB.from_url(url)
        try:
            for status in SUCCESS_STAMPS:
                for state in ("ready", "loading", "interrupted"):
                    check_unfinished_source(db, status, state)
        finally:
            db.close()
