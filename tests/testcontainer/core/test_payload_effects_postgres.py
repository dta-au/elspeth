"""Exercise the local filesystem effects against disposable PostgreSQL schemas."""

import pytest
from tests.testcontainer.core.test_payload_arbitration_postgres import ledger_db as ledger_db
from tests.testcontainer.core.test_payload_arbitration_postgres import postgres_url as postgres_url
from tests.unit.core.payload_ledger.test_effects import canonical as canonical
from tests.unit.core.payload_ledger.test_effects import scope as scope
from tests.unit.core.payload_ledger.test_effects import (
    test_cleanup_requires_committed_exact_invalidation_and_handles_late_temp as test_cleanup_requires_committed_exact_invalidation_and_handles_late_temp,
)
from tests.unit.core.payload_ledger.test_effects import (
    test_nomination_requires_fresh_recount_and_permit as test_nomination_requires_fresh_recount_and_permit,
)
from tests.unit.core.payload_ledger.test_effects import (
    test_old_issuer_stops_after_verified_transfer as test_old_issuer_stops_after_verified_transfer,
)
from tests.unit.core.payload_ledger.test_effects import (
    test_pending_created_after_nomination_wins_recount as test_pending_created_after_nomination_wins_recount,
)

pytestmark = pytest.mark.testcontainer
