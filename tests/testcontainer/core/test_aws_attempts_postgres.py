"""Exercise both AWS renewal owners with PostgreSQL claims."""

import pytest
from tests.integration.engine.test_limiter_wait_ends_with_its_row import AwsRenewalCases
from tests.testcontainer.core.test_call_payload_publication_postgres import call_url as call_url
from tests.testcontainer.core.test_call_payload_publication_postgres import postgres_url as postgres_url

pytestmark = pytest.mark.testcontainer


class TestAwsRenewalPostgres(AwsRenewalCases):
    pass
