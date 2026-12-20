"""Operation publications on one disposable PostgreSQL target."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_operation_payload_publication import OperationCases

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"operation_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:
        yield db


class TestOperationPublicationPostgres(OperationCases):
    """Exercise the same operation writer and durable receipt on PostgreSQL."""
