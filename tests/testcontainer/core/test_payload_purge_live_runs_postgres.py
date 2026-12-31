"""Purge beside live runs on disposable PostgreSQL."""

import pytest
from tests.fixtures import payload_postgres as postgres
from tests.unit.core.payload_ledger import test_purge_live_runs as cases

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url
test_live_writer = cases.test_live_writer_keeps_shared_content_and_can_continue
