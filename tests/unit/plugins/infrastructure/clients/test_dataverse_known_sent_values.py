from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT
from elspeth.plugins.infrastructure.clients.dataverse import DataverseClient, DataverseClientError

_ENVIRONMENT = "https://invented.crm.dynamics.com"


class _Credential:
    def __init__(self, token: str) -> None:
        self._token = token

    def get_token(self, *_scopes: str) -> SimpleNamespace:
        return SimpleNamespace(token=self._token)


def _client(token: str, handler: Any, monkeypatch: pytest.MonkeyPatch) -> DataverseClient:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "invented-dataverse-fingerprint-key")
    monkeypatch.setattr(
        "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
        lambda url, **_kwargs: SimpleNamespace(
            connection_url=url,
            host_header="invented.crm.dynamics.com",
            scheme="https",
            sni_hostname="invented.crm.dynamics.com",
        ),
    )
    client = DataverseClient(environment_url=_ENVIRONMENT, credential=cast(Any, _Credential(token)))
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(handler), timeout=30.0)
    return client


def test_dataverse_replaces_the_request_token_in_rows_and_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    known = "invented-dataverse-token-123456789"
    foreign = "invented-foreign-token-123456789"

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {known}"
        return httpx.Response(
            200,
            json={"value": [{"echo": known, "foreign": foreign}]},
            headers={"x-echo": known, "x-foreign": foreign},
        )

    with closing(_client(known, answer, monkeypatch)) as client:
        page = client.get_page(f"{_ENVIRONMENT}/api/data/v9.2/contacts")

    assert [dict(row) for row in page.rows] == [{"echo": REDACTED_CREDENTIAL_TEXT, "foreign": foreign}]
    assert page.headers["x-echo"] == REDACTED_CREDENTIAL_TEXT
    assert page.headers["x-foreign"] == foreign


def test_dataverse_keeps_an_unregistered_matching_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    known = "invented-dataverse-token-123456789"
    foreign = "invented-foreign-token-123456789"

    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": [{"foreign": foreign}]}, headers={"x-foreign": foreign})

    with closing(_client(known, answer, monkeypatch)) as client:
        page = client.get_page(f"{_ENVIRONMENT}/api/data/v9.2/contacts")

    assert type(page.rows) is tuple
    assert [dict(row) for row in page.rows] == [{"foreign": foreign}]
    assert page.headers["x-foreign"] == foreign


@pytest.mark.parametrize("error_type", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError])
def test_dataverse_replaces_the_request_token_in_transport_errors(
    error_type: type[httpx.HTTPError],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    known = "invented-dataverse-token-123456789"
    foreign = "invented-foreign-token-123456789"

    def answer(request: httpx.Request) -> httpx.Response:
        raise error_type(f"transport held {known} and {foreign}", request=request)

    with closing(_client(known, answer, monkeypatch)) as client, pytest.raises(DataverseClientError) as caught:
        client.get_page(f"{_ENVIRONMENT}/api/data/v9.2/contacts")

    assert REDACTED_CREDENTIAL_TEXT in str(caught.value)
    assert known not in str(caught.value)
    assert foreign in str(caught.value)
