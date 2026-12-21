"""Exercise follow-up and lost disposition replies on disposable PostgreSQL."""

import pytest
from tests.testcontainer.core import test_payload_arbitration_postgres as postgres
from tests.unit.core.payload_ledger import test_purge_followup as cases

pytestmark = pytest.mark.testcontainer
ledger_db = postgres.ledger_db
postgres_url = postgres.postgres_url
test_interrupted_disposition_requires_exact_readback = cases.test_interrupted_disposition_requires_exact_readback
test_closed_group_defers_only_unsettled_members_until_followup = cases.test_closed_group_defers_only_unsettled_members_until_followup
