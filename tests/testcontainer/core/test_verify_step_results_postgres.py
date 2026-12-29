"""Run the streaming verification query on PostgreSQL, including shared-row siblings."""

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline.test_verify_branch_results import check_branch_results, check_wide_expansion

from elspeth.core.landscape import LandscapeDB


@pytest.mark.testcontainer
def test_postgres_verify_branch_results(monkeypatch: pytest.MonkeyPatch) -> None:
    with postgres_test_target(driver="psycopg") as url, LandscapeDB(url) as db:
        check_branch_results(db, monkeypatch)


@pytest.mark.testcontainer
def test_postgres_verify_wide_expansion() -> None:
    with postgres_test_target(driver="psycopg") as url, LandscapeDB(url) as db:
        check_wide_expansion(db, 1000)
