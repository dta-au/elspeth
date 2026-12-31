"""The same transaction ownership checks on a real PostgreSQL engine."""

from collections.abc import Iterator

import pytest
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_transaction_ownership import TransactionOwnershipCases

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


class TestPostgresTransactionOwnership(TransactionOwnershipCases):
    @pytest.fixture(scope="class", params=["psycopg", "psycopg2"])
    def db(self, request: pytest.FixtureRequest) -> Iterator[LandscapeDB]:
        with postgres_test_target(driver=request.param) as url, LandscapeDB.from_url(url) as db:
            yield db
