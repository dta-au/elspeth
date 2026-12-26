"""A killed worker's row comes back on PostgreSQL as well."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.e2e.recovery.test_killed_worker_of_a_running_leader import KilledWorkerCases
from tests.helpers.postgres_target import postgres_test_target

pytestmark = [pytest.mark.testcontainer, pytest.mark.timeout(240)]


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target() as url:
        yield url


class TestPostgresKilledWorker(KilledWorkerCases):
    """The worker and the leader are two processes with sessions of their own."""

    @pytest.fixture
    def database_url(self, postgres_url: str) -> str:
        schema = f"killed_{uuid4().hex}"
        admin = create_engine(postgres_url)
        try:
            with admin.begin() as conn:
                conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
        finally:
            admin.dispose()
        return make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
