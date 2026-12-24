"""Audit export re-drive with independent PostgreSQL renewals."""

from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.integration.pipeline.test_audit_export_renewal import ExportRenewalCases

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def export_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"export_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB(url.render_as_string(hide_password=False), pool_size=2, max_overflow=0, pool_timeout=0.5) as db:
        yield db


class TestPostgresExportRenewal(ExportRenewalCases):
    pass
