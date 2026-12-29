"""Which HTTP requests the audit record calls a read."""

from __future__ import annotations

import pytest

from elspeth.contracts.call_data import HTTPCallRequest, RawCallPayload
from elspeth.contracts.enums import CallEffect
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, HTTPAuditPolicy


def _client(policy: HTTPAuditPolicy, declared: CallEffect) -> AuditedHTTPClient:
    client = object.__new__(AuditedHTTPClient)
    client._audit_policy = policy
    client._post_effect = declared
    return client


def _request(method: str, body: dict[str, object] | None = None) -> HTTPCallRequest:
    return HTTPCallRequest(method=method, url="https://example.test/items", headers={}, json=body)


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_get_and_head_are_reads(method: str) -> None:
    assert _client(HTTPAuditPolicy.GENERIC, CallEffect.CHANGES)._request_effect(_request(method)) is CallEffect.READS


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("declared", list(CallEffect))
def test_every_other_method_is_what_the_client_declares(method: str, declared: CallEffect) -> None:
    assert _client(HTTPAuditPolicy.GENERIC, declared)._request_effect(_request(method)) is declared


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"operation": "read"}, CallEffect.READS),
        ({"operation": "status"}, CallEffect.READS),
        ({"operation": "write"}, CallEffect.CHANGES),
        ({"operation": "other"}, CallEffect.CHANGES),
        ({}, CallEffect.CHANGES),
        (None, CallEffect.CHANGES),
    ],
)
def test_a_flow_request_is_a_read_only_when_it_says_so(body: dict[str, object] | None, expected: CallEffect) -> None:
    assert _client(HTTPAuditPolicy.POWER_AUTOMATE_V1, CallEffect.CHANGES)._request_effect(_request("POST", body)) is expected


def test_a_payload_without_a_method_is_not_called_a_read() -> None:
    client = _client(HTTPAuditPolicy.GENERIC, CallEffect.CHANGES)
    assert client._request_effect(RawCallPayload({"type": "unknown"})) is CallEffect.CHANGES
