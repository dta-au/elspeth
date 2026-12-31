"""Exercise the same scheduler decision CHECK on a real PostgreSQL Landscape."""

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_schema_epoch_and_required_columns import _exercise_pending_decision_integrity

from elspeth.core.landscape.database import LandscapeDB


@pytest.mark.testcontainer
def test_postgresql_pending_decision_integrity() -> None:
    with postgres_test_target(driver="psycopg") as url:
        with LandscapeDB.from_url(url) as db:
            _exercise_pending_decision_integrity(db)
        LandscapeDB.from_url(url, create_tables=False).close()
