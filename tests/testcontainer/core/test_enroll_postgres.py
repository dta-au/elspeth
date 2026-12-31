"""Fresh CLI enrollment with a PostgreSQL Landscape."""

from pathlib import Path

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.cli.test_enroll import assert_enrollment


@pytest.mark.testcontainer
def test_managed_enrollment_postgres(tmp_path: Path) -> None:
    with postgres_test_target(driver="psycopg") as url:
        assert_enrollment(tmp_path, url)
