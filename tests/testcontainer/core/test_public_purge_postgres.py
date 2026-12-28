"""Verify refused maintenance and recovery against a fresh PostgreSQL database."""

from collections.abc import Iterator

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.core.test_public_purge import PublicPurgeCases

pytestmark = pytest.mark.testcontainer


@pytest.fixture
def landscape_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


class TestPublicPurgePostgres(PublicPurgeCases):
    """PostgreSQL with the same on-disk payload and activation contract."""
