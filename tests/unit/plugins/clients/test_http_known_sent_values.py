from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from elspeth.contracts.call_dispatch import PendingCall
from elspeth.contracts.coordination import CoordinationToken
from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES, KnownSentValues
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient


def _accept(_response: httpx.Response) -> None:
    return None


class _Audit:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self._next = 0

    def allocate_operation_call_index(self, _operation_id: str, *, coordination_token: CoordinationToken) -> int:
        index = self._next
        self._next += 1
        return index

    def allocate_call_index(self, _state_id: str, **_claim: Any) -> int:
        self._next += 1
        return self._next - 1

    def begin_call(self, **admission: Any) -> PendingCall:
        def settle(**outcome: Any) -> Any:
            self.records.append({**admission, **outcome})
            return SimpleNamespace(call_id=f"call-{len(self.records)}")

        return PendingCall(settle)

    def record_operation_call(self, **record: Any) -> Any:
        self.records.append(record)
        return SimpleNamespace(call_id=f"call-{len(self.records)}")


def _client(handler: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[AuditedHTTPClient, _Audit]:
    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "invented-known-values-fingerprint-key")
    audit = _Audit()
    coordination = CoordinationToken(run_id="run-known", worker_id="mock:run-known", leader_epoch=1)
    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        execution=audit,
        state_id=None,
        operation_id="operation-known",
        coordination_token=coordination,
        run_id="run-known",
        telemetry_emit=lambda _event: None,
        post_effect=CallEffect.READS,
    )
    assert client._client is not None
    client._client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(handler), timeout=30.0)
    return client, audit


def _record_text(audit: _Audit) -> str:
    return repr(audit.records[-1])


def test_generic_query_value_repeated_by_service_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    known = "invented-query-key-123456789"

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.params["key"] == known
        return httpx.Response(200, text=f"service repeated {known}", headers={"content-type": "text/plain"})

    client, audit = _client(answer, monkeypatch)
    with closing(client):
        response = client.get(
            "https://service.example.test/echo",
            params={"key": known},
            known_sent_values=KnownSentValues((known,)),
            response_classifier=_accept,
        )

    assert response.text == f"service repeated {REDACTED_CREDENTIAL_TEXT}"
    assert known not in _record_text(audit)


def test_control_short_query_value_stays_as_documented(monkeypatch: pytest.MonkeyPatch) -> None:
    short = "short-12-key"

    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"service repeated {short}", headers={"content-type": "text/plain"})

    client, _audit = _client(answer, monkeypatch)
    with closing(client):
        response = client.get(
            "https://service.example.test/echo",
            params={"key": short},
            known_sent_values=KnownSentValues((short,)),
            response_classifier=_accept,
        )

    assert response.text == f"service repeated {short}"


def test_transport_error_keeps_words_but_not_the_sent_value(monkeypatch: pytest.MonkeyPatch) -> None:
    known = "invented-transport-key-123456789"

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"proxy said: Bearer {known}; retry elsewhere", request=request)

    client, audit = _client(fail, monkeypatch)
    with closing(client), pytest.raises(httpx.ConnectError) as caught:
        client.get(
            "https://service.example.test/echo",
            headers={"Authorization": f"Bearer {known}"},
            known_sent_values=KnownSentValues((known,)),
            response_classifier=_accept,
        )

    assert str(caught.value) == f"proxy said: Bearer {REDACTED_CREDENTIAL_TEXT}; retry elsewhere"
    assert known not in _record_text(audit)
    assert caught.value.__cause__ is None


def test_control_ordinary_transport_error_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    message = "proxy said: upstream unavailable; retry elsewhere"

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(message, request=request)

    client, _audit = _client(fail, monkeypatch)
    with closing(client), pytest.raises(httpx.ConnectError) as caught:
        client.get("https://service.example.test/echo", response_classifier=_accept)

    assert str(caught.value) == message


@pytest.mark.parametrize("values", [("shorter", "longer"), ("longer", "shorter")])
def test_longer_value_is_replaced_before_its_substring(monkeypatch: pytest.MonkeyPatch, values: tuple[str, str]) -> None:
    shorter = "middle-credential"
    longer = f"prefix-{shorter}-suffix"

    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=longer, headers={"content-type": "text/plain", "x-echo": longer})

    by_name = {"shorter": shorter, "longer": longer}
    client, audit = _client(answer, monkeypatch)
    with closing(client):
        response = client.get(
            "https://service.example.test/echo",
            known_sent_values=KnownSentValues(tuple(by_name[name] for name in values)),
            response_classifier=_accept,
        )

    assert response.text == REDACTED_CREDENTIAL_TEXT
    assert response.headers["x-echo"] == REDACTED_CREDENTIAL_TEXT
    assert "prefix-" not in _record_text(audit) and "-suffix" not in _record_text(audit)


def test_ordinary_sensitive_named_header_does_not_define_a_value(monkeypatch: pytest.MonkeyPatch) -> None:
    ordinary = "client-credentials"

    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"use {ordinary}", headers={"content-type": "text/plain", "x-echo": ordinary})

    client, audit = _client(answer, monkeypatch)
    with closing(client):
        response = client.get(
            "https://service.example.test/echo",
            headers={"X-Auth-Mode": ordinary},
            response_classifier=_accept,
        )

    assert response.text == f"use {ordinary}"
    assert response.headers["x-echo"] == ordinary
    assert ordinary in _record_text(audit)


def test_control_ordinary_header_name_and_value_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    ordinary = "client-credentials"

    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"use {ordinary}", headers={"content-type": "text/plain"})

    client, _audit = _client(answer, monkeypatch)
    with closing(client):
        response = client.get(
            "https://service.example.test/echo",
            headers={"X-Mode": ordinary},
            response_classifier=_accept,
        )

    assert response.text == f"use {ordinary}"
