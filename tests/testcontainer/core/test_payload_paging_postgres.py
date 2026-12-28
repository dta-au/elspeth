"""Observe PostgreSQL cursor fetch sizes and bind counts."""

from typing import Any

import psycopg
import pytest
from sqlalchemy import event
from tests.fixtures import payload_postgres
from tests.fixtures.payload_postgres import postgres_url as postgres_url
from tests.unit.core.payload_ledger.test_paging import PagingCases, RecordingCursor

ledger_db = payload_postgres.ledger_db
pytestmark = pytest.mark.testcontainer


class _ServerCursor(psycopg.ServerCursor, RecordingCursor):
    def fetchmany(self, size: int = 0) -> list[Any]:
        rows = super().fetchmany(size)
        self.fetched(size, len(rows))
        return rows


@pytest.fixture(autouse=True)
def install_cursor(ledger_db):
    @event.listens_for(ledger_db.engine, "checkout")
    def configure(driver: psycopg.Connection, record: object, proxy: object) -> None:
        driver.server_cursor_factory = _ServerCursor


class TestPostgresPaging(PagingCases):
    """Use the real PostgreSQL DBAPI and a new schema for each test."""
