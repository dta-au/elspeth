"""Measure actual named PostgreSQL cursors and final-page update counts."""

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import create_engine, event, make_url
from tests.helpers.postgres_target import postgres_test_target
from tests.unit.core.payload_ledger.test_paging import PagingCases, RecordingCursor, omitted_update

from elspeth.core.landscape.database import LandscapeDB

pytestmark = pytest.mark.testcontainer


class _ServerCursor(psycopg.ServerCursor, RecordingCursor):
    def fetchmany(self, size: int = 0) -> list[Any]:
        rows = super().fetchmany(size)
        self.fetched(size, len(rows))
        return rows


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    with postgres_test_target(driver="psycopg") as url:
        yield url


@pytest.fixture
def ledger_db(postgres_url: str) -> Iterator[LandscapeDB]:
    schema = f"paging_{uuid4().hex}"
    admin = create_engine(postgres_url)
    try:
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    finally:
        admin.dispose()
    url = make_url(postgres_url).update_query_dict({"options": f"-csearch_path={schema}"})
    with LandscapeDB.from_url(url.render_as_string(hide_password=False)) as db:

        @event.listens_for(db.engine, "checkout")
        def install_cursor(driver: psycopg.Connection, record: object, proxy: object) -> None:
            driver.server_cursor_factory = _ServerCursor

        yield db


@pytest.fixture
def omit_tail(ledger_db: LandscapeDB, target: str) -> None:
    table, operation, condition = omitted_update(target)
    with ledger_db.write_connection() as conn:
        conn.exec_driver_sql("CREATE FUNCTION omit_last() RETURNS trigger AS $$ BEGIN RETURN NULL; END; $$ LANGUAGE plpgsql")
        conn.exec_driver_sql(
            f"CREATE TRIGGER drop_last BEFORE {operation} ON {table} FOR EACH ROW WHEN ({condition}) EXECUTE FUNCTION omit_last()"
        )


class TestPostgresPaging(PagingCases):
    """Use the real PostgreSQL DBAPI and a new schema for each test."""
