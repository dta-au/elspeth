"""Two runs beside each other against a fresh PostgreSQL database."""

from collections.abc import Iterator

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.core.test_two_runs_on_one_landscape import TwoRunsCases

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def landscape_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg2") as url:
        yield url


class TestTwoRunsPostgres(TwoRunsCases):
    """Both runs need the row of the payload namespace."""
