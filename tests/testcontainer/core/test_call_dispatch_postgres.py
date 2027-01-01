"""Run the same durable dispatch contracts under PostgreSQL."""

import pytest
from tests.testcontainer.core.test_call_payload_publication_postgres import call_url as call_url
from tests.testcontainer.core.test_call_payload_publication_postgres import postgres_url as postgres_url
from tests.unit.core.landscape.test_call_dispatch import DispatchCases

pytestmark = pytest.mark.testcontainer


class TestPostgresDispatch(DispatchCases):
    pass
