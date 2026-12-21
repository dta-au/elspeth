"""Bounded private purges on a disposable PostgreSQL schema and tmp_path."""

import pytest
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.core.payload_ledger.test_executor import ExecutorCases

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url


class TestPostgresExecutor(ExecutorCases):
    """Run the executor cases on the PostgreSQL authority."""
