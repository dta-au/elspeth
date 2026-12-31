"""Call publication on a disposable PostgreSQL database."""

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.fixtures import payload_postgres
from tests.unit.core.landscape.test_call_payload_publication import CallPublicationCases

postgres_url = payload_postgres.postgres_url
pytestmark = pytest.mark.testcontainer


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
