"""Run a purge beside a run against a fresh PostgreSQL database."""

from collections.abc import Iterator

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.core.test_purge_beside_a_run import PurgeBesideARunCases

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def landscape_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


class TestPurgeBesideARunPostgres(PurgeBesideARunCases):
    """Both processes need the row of the payload namespace."""
