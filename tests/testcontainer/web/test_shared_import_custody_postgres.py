"""Session import custody on fresh, private PostgreSQL schemas."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import Engine, create_engine, make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.web.shareable_reviews.test_import_custody import ImportCustodyCases

from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.schema import initialize_session_schema

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def sessions(postgres_url: str) -> Iterator[Engine]:
    schema = f"shared_import_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    engine = create_session_engine(url.render_as_string(hide_password=False))
    try:
        initialize_session_schema(engine)
        yield engine
    finally:
        engine.dispose()


class TestPostgresImportCustody(ImportCustodyCases):
    """Run the same transfer decisions on the PostgreSQL Sessions store."""
