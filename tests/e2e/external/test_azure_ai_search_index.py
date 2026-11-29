"""Live E2E test for the Azure AI Search index client and its read-back.

Skips unless an operator supplies a disposable index whose key field is ``id``
and which has a retrievable, searchable string field ``content``:
TEST_AZURE_SEARCH_ENDPOINT, TEST_AZURE_SEARCH_INDEX, TEST_AZURE_SEARCH_ADMIN_KEY.
"""

from __future__ import annotations

import os
import uuid

import pytest

from elspeth.plugins.infrastructure.clients.azure_search_index import AzureSearchIndexClient

pytestmark = pytest.mark.e2e

_ENDPOINT = os.environ.get("TEST_AZURE_SEARCH_ENDPOINT")
_INDEX = os.environ.get("TEST_AZURE_SEARCH_INDEX")
_ADMIN_KEY = os.environ.get("TEST_AZURE_SEARCH_ADMIN_KEY")


@pytest.fixture(scope="module")
def client() -> AzureSearchIndexClient:
    if not (_ENDPOINT and _INDEX and _ADMIN_KEY):
        pytest.skip("TEST_AZURE_SEARCH_ENDPOINT / _INDEX / _ADMIN_KEY not set — requires a disposable Azure AI Search index")
    return AzureSearchIndexClient(
        endpoint=_ENDPOINT,
        index=_INDEX,
        api_version="2024-07-01",
        api_key=_ADMIN_KEY,
        use_managed_identity=False,
        client_id=None,
        request_timeout=30.0,
        limiter=None,
    )


def test_an_indexed_document_reads_back_exactly(client: AzureSearchIndexClient) -> None:
    key = f"elspeth-e2e-{uuid.uuid4().hex}"
    outcome = client.index_document({"id": key, "content": "ELSPETH live index check"}, key_field="id")
    assert outcome.succeeded
    assert outcome.key == key
    found = client.lookup_document(key, select=("id", "content"))
    assert found is not None
    # Azure may add OData annotations such as @odata.context beside the selected fields.
    assert {name: found[name] for name in ("id", "content")} == {"id": key, "content": "ELSPETH live index check"}


def test_an_absent_document_reads_back_as_none(client: AzureSearchIndexClient) -> None:
    assert client.lookup_document(f"elspeth-e2e-absent-{uuid.uuid4().hex}", select=("id",)) is None
