"""The key that an Azure step sends is in neither its record nor its answer, even if the service repeats it."""

from __future__ import annotations

from contextlib import closing
from typing import Any

import httpx
import pytest

from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT
from tests.fixtures.factories import make_context
from tests.unit.plugins.clients.test_http_known_sent_values import _accept, _Audit
from tests.unit.plugins.transforms.azure.test_azure_response_admission import _safety_transform
from tests.unit.plugins.transforms.azure.test_document_intelligence import _t_for_lro

_KEY = "invented-azure-key-123456789"
_OTHER = "invented-other-key-123456789"


@pytest.mark.parametrize("make", (_safety_transform, _t_for_lro), ids=("safety check", "document"))
def test_azure_steps_replace_the_key_they_send(make: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "invented-azure-fingerprint-key")
    audit = _Audit()

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["Ocp-Apim-Subscription-Key"] == _KEY
        return httpx.Response(200, json={"echo": _KEY, "other": _OTHER}, headers={"x-echo": _KEY})

    with closing(make(api_key=_KEY)) as transform:
        transform._recorder = audit
        transform._run_id = "run-known"
        transform._telemetry_emit = lambda _event: None
        ctx = make_context()
        client = transform._get_http_client(ctx.state_id, ctx=ctx)
        client._client.close()
        client._client = httpx.Client(transport=httpx.MockTransport(answer), headers=client._client.headers)
        with closing(client):
            response = client.post("https://service.example.test/echo", json={"a": 1}, response_classifier=_accept)

    assert response.json() == {"echo": REDACTED_CREDENTIAL_TEXT, "other": _OTHER}
    assert response.headers["x-echo"] == REDACTED_CREDENTIAL_TEXT
    assert _KEY not in repr(audit.records)
    assert _OTHER in repr(audit.records)
