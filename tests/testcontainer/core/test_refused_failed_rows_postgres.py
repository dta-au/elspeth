"""PostgreSQL proof that the shared count takes the failed rows that their output refused, and no other row."""

from __future__ import annotations

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_rejected_rows import assert_only_failed_rows_are_taken

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


def test_only_failed_rows_of_the_asked_runs_are_taken_on_postgres() -> None:
    with postgres_test_target(driver="psycopg") as postgres_url:
        db = LandscapeDB.from_url(postgres_url)
        try:
            assert db.engine.dialect.name == "postgresql"
            assert_only_failed_rows_are_taken(db)
        finally:
            db.close()
