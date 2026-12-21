"""Call publication on a disposable PostgreSQL database."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.landscape.test_call_payload_publication import CallPublicationCases

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def call_url(postgres_url: str) -> str:
    schema = f"calls_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    return make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)


class TestPostgresCallPublication(CallPublicationCases):
    """Exercise publication and readback with PostgreSQL row locks."""
