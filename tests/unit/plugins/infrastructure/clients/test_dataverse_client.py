"""Tests for DataverseClient — OData v4 REST API client for Microsoft Dataverse.

Covers all spec-required scenarios:
- DataverseAuthConfig validation (service principal missing fields, managed identity, mutual exclusion)
- Error classification (status code -> retryable/non-retryable, 401 force-refresh path)
- Pagination link following (mock responses with @odata.nextLink)
- @odata.nextLink SSRF validation (reject cross-host nextLink URLs)
- FetchXML paging cookie injection via ElementTree (cookie with XML metacharacters)
- Retry-After cap enforcement (value exceeding max -> non-retryable)
- DataversePageResponse invariants (next_link and paging_cookie mutually exclusive)
- Domain allowlist validation (valid Dataverse domains, rejected non-Dataverse domains)
- Empty-page guard (3 consecutive empty pages -> error)
- JSON parse strict rejection (NaN/Infinity -> DataverseClientError)
- Redirect rejection (3xx -> non-retryable error)
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import httpx
import pytest

from elspeth.contracts.errors import AuditIntegrityError, LimiterWaitExceeded
from elspeth.contracts.http_header_values import InvalidHTTPHeaderValue
from elspeth.contracts.sink_effect_timing import MemberCallTiming, member_call_timing
from elspeth.core.security.web import SSRFBlockedError, SSRFSafeRequest
from elspeth.plugins.infrastructure.clients.dataverse import (
    DataverseAuthConfig,
    DataverseClient,
    DataverseClientError,
    DataverseHeaderRefusal,
    DataverseLimiterRefusal,
    DataverseNotConnected,
    DataversePageResponse,
    _validate_domain_allowlist,
    dataverse_request_headers,
    validate_additional_domain,
)
from elspeth.plugins.infrastructure.clients.deadline import deadline_bound_client
from elspeth.plugins.infrastructure.clients.fingerprinting import fingerprint_headers

# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


class FakeCredential:
    """Mock azure-identity credential that returns a static token."""

    def get_token(self, *scopes: str) -> SimpleNamespace:
        return SimpleNamespace(token="fake-token-123")


def _make_json_response(
    body: dict[str, Any] | list[Any],
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Build an httpx.Response with JSON body."""
    resp_headers = {"content-type": "application/json"}
    if headers:
        resp_headers.update(headers)
    return httpx.Response(
        status_code=status_code,
        json=body,
        headers=resp_headers,
    )


def _make_text_response(
    text: str,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Build an httpx.Response with raw text body."""
    resp_headers = {"content-type": "application/json"}
    if headers:
        resp_headers.update(headers)
    return httpx.Response(
        status_code=status_code,
        text=text,
        headers=resp_headers,
    )


def _make_empty_response(
    status_code: int = 204,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Build an httpx.Response with no body (204 No Content style)."""
    return httpx.Response(
        status_code=status_code,
        text="",
        headers=headers or {},
    )


class MockTransport(httpx.BaseTransport):
    """httpx mock transport that returns pre-configured responses."""

    def __init__(self, responses: list[httpx.Response] | None = None) -> None:
        self._responses = list(responses or [])
        self._call_index = 0
        self.requests: list[httpx.Request] = []

    def add_response(self, response: httpx.Response) -> None:
        self._responses.append(response)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._call_index >= len(self._responses):
            raise RuntimeError(
                f"MockTransport exhausted: got request #{self._call_index + 1} but only {len(self._responses)} responses configured"
            )
        response = self._responses[self._call_index]
        self._call_index += 1
        return response


ENV_URL = "https://myorg.crm.dynamics.com"


def _make_ssrf_safe(url: str) -> SSRFSafeRequest:
    """Build a fake SSRFSafeRequest that connects to the original URL.

    In tests using MockTransport, we don't need actual IP pinning.
    The SSRFSafeRequest just needs to produce a valid URL that the
    transport can handle. We use 127.0.0.1 as the resolved IP since
    MockTransport ignores the actual connection target.
    """
    parsed = urllib.parse.urlparse(url)
    hostname = parsed.hostname or "localhost"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return SSRFSafeRequest(
        original_url=url,
        resolved_ip="127.0.0.1",
        host_header=hostname,
        port=port,
        path=path,
        scheme=parsed.scheme,
        bare_hostname=hostname,
    )


@pytest.fixture(autouse=True)
def _bypass_ssrf_dns():
    """Dataverse unit tests use MockTransport; bypass live DNS pinning by default."""
    with patch(
        "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
        side_effect=lambda url, **_kwargs: _make_ssrf_safe(url),
    ):
        yield


@pytest.fixture()
def transport() -> MockTransport:
    return MockTransport()


@pytest.fixture()
def client(transport: MockTransport) -> DataverseClient:
    """Create a DataverseClient with mock transport and SSRF validation bypassed.

    The throttle-wait budget is zero so a throttled (429/503) response is
    raised as classified rather than waited out and re-sent; the waiting
    path is pinned in test_dataverse_retry_after.py.
    """
    c = DataverseClient(
        environment_url=ENV_URL,
        credential=FakeCredential(),  # type: ignore[arg-type]  # test fake
        throttle_wait_budget_seconds=0.0,
    )
    # Replace the internal httpx.Client with one using our mock transport
    c._client.close()
    c._client = httpx.Client(transport=transport, timeout=30.0)
    return c


def test_verify_callback_refuses_before_token_dns_or_http() -> None:
    def refuse(_url: str, _extra_headers: Mapping[str, str]) -> None:
        raise AuditIntegrityError("archived source call missing")

    client = DataverseClient(environment_url=ENV_URL, credential=cast(Any, FakeCredential()), before_request=refuse)
    url = f"{ENV_URL}/api/data/v9.2/contacts"
    with (
        patch.object(client, "_auth_headers", side_effect=AssertionError("token acquired")),
        patch.object(client, "_validate_url_ssrf", side_effect=AssertionError("DNS resolved")),
        patch.object(client._client, "stream", side_effect=AssertionError("HTTP dispatched")),
        pytest.raises(AuditIntegrityError, match="archived source call missing"),
    ):
        client.get_page(url)
    client.close()


def test_verify_callback_refuses_next_link_before_dns_or_http() -> None:
    initial_url = f"{ENV_URL}/api/data/v9.2/contacts"
    next_url = f"{initial_url}?$skiptoken=next"

    def admit(url: str, _extra_headers: Mapping[str, str]) -> None:
        if url == next_url:
            raise AuditIntegrityError("archived next page missing")

    client = DataverseClient(environment_url=ENV_URL, credential=cast(Any, FakeCredential()), before_request=admit)
    transport = MockTransport([_make_json_response({"value": [{"contactid": "1"}], "@odata.nextLink": next_url})])
    client._client.close()
    client._client = httpx.Client(transport=transport, timeout=30.0)
    with (
        patch.object(client, "_validate_url_ssrf", wraps=client._validate_url_ssrf) as dns,
        pytest.raises(AuditIntegrityError, match="archived next page missing"),
    ):
        list(client.paginate_odata(initial_url))
    assert dns.call_count == 1
    assert len(transport.requests) == 1
    client.close()


def test_refused_odata_continuation_stops_after_one_preflight_before_dns_or_auth(
    client: DataverseClient, transport: MockTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"{ENV_URL}/api/data/v9.2/contacts"
    next_url = f"{url}?$skiptoken=next"
    transport.add_response(_make_json_response({"value": [{"contactid": "1"}], "@odata.nextLink": next_url}))
    preflights: list[str] = []

    def refuse() -> None:
        raise LimiterWaitExceeded("dataverse_source", 1.25)

    monkeypatch.setattr(client, "_before_request", lambda url, _headers: preflights.append(url))
    pages = client.paginate_odata(url)
    assert next(pages).next_link == next_url
    monkeypatch.setattr(client, "_limiter", SimpleNamespace(acquire=refuse))
    with (
        patch.object(client, "_validate_url_ssrf", side_effect=AssertionError("DNS resolved")),
        patch.object(client, "_auth_headers", side_effect=AssertionError("token acquired")),
        pytest.raises(DataverseLimiterRefusal) as raised,
    ):
        next(pages)
    assert raised.value.request_url == next_url
    assert preflights == [url, next_url]
    assert len(transport.requests) == 1


# ---------------------------------------------------------------------------
# DataverseAuthConfig validation
# ---------------------------------------------------------------------------


class TestDataverseAuthConfig:
    """Pydantic model validation for auth configuration."""

    def test_service_principal_valid(self) -> None:
        config = DataverseAuthConfig(
            method="service_principal",
            tenant_id="tid-123",
            client_id="cid-456",
            client_secret="secret-789",
        )
        assert config.method == "service_principal"
        assert config.tenant_id == "tid-123"

    def test_service_principal_missing_tenant_id(self) -> None:
        with pytest.raises(ValueError, match="tenant_id"):
            DataverseAuthConfig(
                method="service_principal",
                client_id="cid-456",
                client_secret="secret-789",
            )

    def test_service_principal_missing_client_id(self) -> None:
        with pytest.raises(ValueError, match="client_id"):
            DataverseAuthConfig(
                method="service_principal",
                tenant_id="tid-123",
                client_secret="secret-789",
            )

    def test_service_principal_missing_client_secret(self) -> None:
        with pytest.raises(ValueError, match="client_secret"):
            DataverseAuthConfig(
                method="service_principal",
                tenant_id="tid-123",
                client_id="cid-456",
            )

    def test_service_principal_all_missing(self) -> None:
        with pytest.raises(ValueError, match=r"tenant_id.*client_id.*client_secret"):
            DataverseAuthConfig(method="service_principal")

    def test_service_principal_whitespace_only_rejected(self) -> None:
        """Whitespace-only strings are treated as missing."""
        with pytest.raises(ValueError, match="tenant_id"):
            DataverseAuthConfig(
                method="service_principal",
                tenant_id="   ",
                client_id="cid-456",
                client_secret="secret-789",
            )

    def test_managed_identity_valid(self) -> None:
        config = DataverseAuthConfig(method="managed_identity")
        assert config.method == "managed_identity"
        # SP fields default to None and are not required
        assert config.tenant_id is None

    def test_managed_identity_ignores_sp_fields(self) -> None:
        """managed_identity does not validate SP fields even if provided."""
        config = DataverseAuthConfig(
            method="managed_identity",
            tenant_id="ignored",
        )
        assert config.tenant_id == "ignored"

    def test_invalid_method_rejected(self) -> None:
        with pytest.raises(ValueError):
            DataverseAuthConfig(method="password")

    def test_extra_fields_rejected(self) -> None:
        """extra='forbid' prevents unknown fields."""
        with pytest.raises(ValueError):
            DataverseAuthConfig(
                method="managed_identity",
                unknown_field="value",  # type: ignore[call-arg]
            )


# ---------------------------------------------------------------------------
# DataversePageResponse invariants
# ---------------------------------------------------------------------------


class TestDataversePageResponse:
    """Dataclass invariant validation."""

    def test_next_link_and_paging_cookie_mutually_exclusive(self) -> None:
        with pytest.raises(ValueError, match="mutually exclusive"):
            DataversePageResponse(
                status_code=200,
                rows=[],
                latency_ms=10.0,
                headers={},
                request_headers={"Authorization": "Bearer fake"},
                request_url="https://example.crm.dynamics.com/api/data/v9.2/contacts",
                next_link="https://example.crm.dynamics.com/next",
                paging_cookie="<cookie/>",
                more_records=True,
            )

    def test_next_link_only(self) -> None:
        page = DataversePageResponse(
            status_code=200,
            rows=[{"id": 1}],
            latency_ms=10.0,
            headers={},
            request_headers={"Authorization": "Bearer fake"},
            request_url="https://example.crm.dynamics.com/api/data/v9.2/contacts",
            next_link="https://example.crm.dynamics.com/next",
            paging_cookie=None,
            more_records=True,
        )
        assert page.next_link is not None
        assert page.paging_cookie is None

    def test_paging_cookie_only(self) -> None:
        page = DataversePageResponse(
            status_code=200,
            rows=[{"id": 1}],
            latency_ms=10.0,
            headers={},
            request_headers={"Authorization": "Bearer fake"},
            request_url="https://example.crm.dynamics.com/api/data/v9.2/contacts",
            next_link=None,
            paging_cookie="<cookie/>",
            more_records=True,
        )
        assert page.paging_cookie is not None
        assert page.next_link is None

    def test_neither_pagination_marker(self) -> None:
        page = DataversePageResponse(
            status_code=200,
            rows=[{"id": 1}],
            latency_ms=10.0,
            headers={},
            request_headers={"Authorization": "Bearer fake"},
            request_url="https://example.crm.dynamics.com/api/data/v9.2/contacts",
            next_link=None,
            paging_cookie=None,
            more_records=False,
        )
        assert page.more_records is False


# ---------------------------------------------------------------------------
# Domain allowlist validation
# ---------------------------------------------------------------------------


class TestDomainAllowlist:
    """Domain allowlist pre-filtering for SSRF prevention."""

    @pytest.mark.parametrize(
        "hostname",
        [
            "myorg.crm.dynamics.com",
            "myorg.crm2.dynamics.com",
            "myorg.crm9.dynamics.com",
            "myorg.crm.microsoftdynamics.us",
            "myorg.crm.appsplatform.us",
            "myorg.crm.microsoftdynamics.de",
            "myorg.crm.dynamics.cn",
        ],
    )
    def test_valid_dataverse_domains(self, hostname: str) -> None:
        assert _validate_domain_allowlist(hostname) is True

    @pytest.mark.parametrize(
        "hostname",
        [
            "evil.com",
            "crm.dynamics.com.evil.com",
            "169.254.169.254",
            "localhost",
            "myorg.dynamics.com",  # missing crm. prefix
            "myorg.crm99.dynamics.com",  # not in allowlist
        ],
    )
    def test_rejected_non_dataverse_domains(self, hostname: str) -> None:
        assert _validate_domain_allowlist(hostname) is False

    def test_additional_domains_appended(self) -> None:
        hostname = "custom.crm15.dynamics.com"
        assert _validate_domain_allowlist(hostname) is False
        assert _validate_domain_allowlist(hostname, additional_domains=("*.crm15.dynamics.com",)) is True

    def test_constructor_rejects_non_dataverse_url(self) -> None:
        with pytest.raises(DataverseClientError, match="does not match"):
            DataverseClient(
                environment_url="https://evil.example.com",
                credential=FakeCredential(),  # type: ignore[arg-type]  # test fake
            )

    def test_constructor_rejects_unparseable_url(self) -> None:
        with pytest.raises(DataverseClientError, match="Cannot extract hostname"):
            DataverseClient(
                environment_url="not-a-url",
                credential=FakeCredential(),  # type: ignore[arg-type]  # test fake
            )

    @pytest.mark.parametrize(
        ("environment_url", "match"),
        [
            ("http://myorg.crm.dynamics.com", "HTTPS"),
            ("https://user:pass@myorg.crm.dynamics.com", "embedded credentials"),
        ],
    )
    def test_constructor_rejects_credential_unsafe_environment_url(self, environment_url: str, match: str) -> None:
        with pytest.raises(DataverseClientError, match=match):
            DataverseClient(
                environment_url=environment_url,
                credential=FakeCredential(),  # type: ignore[arg-type]  # test fake
            )


class TestValidateAdditionalDomain:
    """Safety regex for user-provided additional domain patterns."""

    @pytest.mark.parametrize(
        "pattern",
        [
            "*.crm.dynamics.com",
            "localhost.dynamics.com",
            "*.crm.dynamics.cn",
            "*.crm.microsoftdynamics.us",
            "*.custom.appsplatform.us",
            "myorg.crm.microsoftdynamics.de",
        ],
    )
    def test_valid_patterns_accepted(self, pattern: str) -> None:
        validate_additional_domain(pattern)  # should not raise

    @pytest.mark.parametrize(
        "pattern",
        [
            "*.evil.com",
            "*.example.org",
            "*.dynamics.evil.com",
            "anything",
            "",
            "evil.com",
        ],
    )
    def test_invalid_patterns_rejected(self, pattern: str) -> None:
        """Patterns not targeting a legitimate Microsoft sovereign cloud TLD are rejected."""
        with pytest.raises(ValueError, match="rejected"):
            validate_additional_domain(pattern)


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------


class TestErrorClassification:
    """HTTP status code to retryable/non-retryable classification."""

    def test_429_retryable_within_cap(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(httpx.Response(status_code=429, headers={"retry-after": "5"}, text=""))
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is True
        assert exc_info.value.status_code == 429

    def test_429_exceeding_cap_non_retryable(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(httpx.Response(status_code=429, headers={"retry-after": "300"}, text=""))
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is False
        assert "exceeding cap" in str(exc_info.value)

    def test_429_no_retry_after_header_defaults(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(httpx.Response(status_code=429, text=""))
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is True

    def test_401_retryable_first_time(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(httpx.Response(status_code=401, text=""))
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is True

    def test_401_non_retryable_after_auth_retry(self, client: DataverseClient, transport: MockTransport) -> None:
        client._auth_retried = True
        transport.add_response(httpx.Response(status_code=401, text=""))
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is False

    @pytest.mark.parametrize(
        ("status_code", "retryable"),
        [
            (400, False),
            (403, False),
            (404, False),
            (409, False),
            (412, False),
            (500, True),
            (502, True),
            (503, True),
        ],
    )
    def test_status_code_classification(
        self,
        client: DataverseClient,
        transport: MockTransport,
        status_code: int,
        retryable: bool,
    ) -> None:
        transport.add_response(httpx.Response(status_code=status_code, text=""))
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is retryable
        assert exc_info.value.status_code == status_code


# ---------------------------------------------------------------------------
# Redirect rejection
# ---------------------------------------------------------------------------


class TestRedirectRejection:
    """3xx responses are rejected as non-retryable (SSRF protection)."""

    @pytest.mark.parametrize("status_code", [301, 302, 307, 308])
    def test_redirect_non_retryable(
        self,
        client: DataverseClient,
        transport: MockTransport,
        status_code: int,
    ) -> None:
        transport.add_response(
            httpx.Response(
                status_code=status_code,
                headers={"location": "https://evil.com/steal"},
                text="",
            )
        )
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is False
        assert exc_info.value.status_code == status_code
        assert "Redirect" in str(exc_info.value)


# ---------------------------------------------------------------------------
# JSON parse strict rejection
# ---------------------------------------------------------------------------


class TestJsonParseStrictRejection:
    """NaN/Infinity in JSON responses are rejected at the Tier 3 boundary."""

    def test_nan_in_response_rejected(self, client: DataverseClient, transport: MockTransport) -> None:
        # Python json.dumps with allow_nan=True produces NaN literal
        nan_json = json.dumps({"value": [{"x": float("nan")}]}, allow_nan=True)
        transport.add_response(
            httpx.Response(
                status_code=200,
                text=nan_json,
                headers={"content-type": "application/json"},
            )
        )
        with pytest.raises(DataverseClientError, match="Invalid JSON"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")

    def test_infinity_in_response_rejected(self, client: DataverseClient, transport: MockTransport) -> None:
        inf_json = json.dumps({"value": [{"x": float("inf")}]}, allow_nan=True)
        transport.add_response(
            httpx.Response(
                status_code=200,
                text=inf_json,
                headers={"content-type": "application/json"},
            )
        )
        with pytest.raises(DataverseClientError, match="Invalid JSON"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")

    def test_malformed_json_rejected(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(
            httpx.Response(
                status_code=200,
                text="{not valid json}",
                headers={"content-type": "application/json"},
            )
        )
        with pytest.raises(DataverseClientError, match="Invalid JSON"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")


# ---------------------------------------------------------------------------
# Successful response parsing
# ---------------------------------------------------------------------------


class TestSuccessfulResponses:
    """Valid response parsing and structure extraction."""

    def test_odata_value_array_extracted(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(_make_json_response({"value": [{"id": 1}, {"id": 2}]}))
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert len(page.rows) == 2
        assert dict(page.rows[0]) == {"id": 1}
        assert page.status_code == 200

    def test_single_record_response(self, client: DataverseClient, transport: MockTransport) -> None:
        """Response without 'value' key is treated as single-record."""
        transport.add_response(_make_json_response({"id": 42, "name": "test"}))
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/accounts(42)")
        assert [dict(r) for r in page.rows] == [{"id": 42, "name": "test"}]

    @pytest.mark.parametrize("status", [200, 204, 205])
    def test_empty_get_refused(
        self, client: DataverseClient, transport: MockTransport, monkeypatch: pytest.MonkeyPatch, status: int
    ) -> None:
        url = f"{ENV_URL}/api/data/v9.2/accounts"
        monkeypatch.setattr(client, "_limiter", SimpleNamespace(acquire=lambda: None))
        transport.add_response(_make_empty_response(status))
        with member_call_timing() as measurements, pytest.raises(DataverseClientError) as raised:
            client.get_page(url)

        error = raised.value
        assert error.retryable is False
        assert error.error_category == "protocol_error"
        assert error.status_code == status
        assert f"HTTP {status}" in str(error) and "no body" in str(error)
        assert error.request_url == url
        assert error.request_headers == fingerprint_headers(client.get_auth_headers())
        assert error.latency_ms is not None and error.limiter_wait_ms is not None
        assert measurements.total == MemberCallTiming(error.latency_ms, error.limiter_wait_ms, (status,))
        assert [request.method for request in transport.requests] == ["GET"]

    @pytest.mark.parametrize("status", [204, 205])
    def test_get_status_forbids_body_even_with_bytes(self, client: DataverseClient, transport: MockTransport, status: int) -> None:
        transport.add_response(_make_json_response({"value": [{"name": "unread-record"}]}, status))
        with pytest.raises(DataverseClientError) as raised:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert str(raised.value) == f"Dataverse GET returned HTTP {status} with no body"
        assert raised.value.status_code == status and not raised.value.retryable

    def test_whitespace_get_is_invalid_json(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(_make_text_response(" \t\r\n"))
        with pytest.raises(DataverseClientError, match="Invalid JSON") as raised:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert raised.value.status_code == 200 and not raised.value.retryable
        assert raised.value.error_category == "protocol_error"

    @pytest.mark.parametrize("charset", ["utf-8", "latin1"])
    @pytest.mark.parametrize("method", ["GET", "PATCH"])
    def test_invalid_utf8_cannot_become_row_data(
        self, client: DataverseClient, transport: MockTransport, charset: str, method: str
    ) -> None:
        url = f"{ENV_URL}/api/data/v9.2/accounts"
        transport.add_response(
            httpx.Response(
                200, content=b'{"value":[{"name":"private\xff"}]}', headers={"Content-Type": f"application/json; charset={charset}"}
            )
        )
        with pytest.raises(DataverseClientError) as raised:
            if method == "GET":
                client.get_page(url)
            else:
                client.upsert(url, {"name": "test"})
        error = raised.value
        assert error.status_code == 200 and not error.retryable
        assert error.latency_ms is not None and error.request_url == url
        assert error.request_headers is not None and "private" not in str(error)

    def test_error_status_precedes_character_decoding(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(httpx.Response(503, content=b"\xff", headers={"Retry-After": "7"}))
        with pytest.raises(DataverseClientError) as raised:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert raised.value.status_code == 503
        assert raised.value.retryable and raised.value.retry_after == 7.0

    def test_non_dict_json_rejected(self, client: DataverseClient, transport: MockTransport) -> None:
        """A JSON array at top level is rejected (expected object)."""
        transport.add_response(
            httpx.Response(
                status_code=200,
                text="[1, 2, 3]",
                headers={"content-type": "application/json"},
            )
        )
        with pytest.raises(DataverseClientError, match="Expected JSON object"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")

    def test_value_not_array_rejected(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(_make_json_response({"value": "not-a-list"}))
        with pytest.raises(DataverseClientError, match="Expected 'value' to be an array"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")

    def test_next_link_non_string_rejected(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(_make_json_response({"value": [], "@odata.nextLink": 12345}))
        with pytest.raises(DataverseClientError, match=r"@odata.nextLink.*string"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")

    @pytest.mark.parametrize(
        "body",
        [
            {"value": [], "@odata.nextLink": 123},
            {"value": [], "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": 456},
            {"value": [], "@Microsoft.Dynamics.CRM.morerecords": "maybe"},
            {"value": [], "@Microsoft.Dynamics.CRM.morerecords": 3.14},
        ],
    )
    def test_pagination_validation_errors_preserve_request_context(
        self, client: DataverseClient, transport: MockTransport, body: dict[str, Any]
    ) -> None:
        """elspeth-392c13aff0: pagination-metadata validation errors must carry
        request_url and fingerprinted request_headers like the neighbouring protocol
        errors, so source/sink error audits can record the outbound context."""
        transport.add_response(_make_json_response(body))
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        err = exc_info.value
        assert err.request_url is not None, f"request_url dropped for {body}"
        assert err.request_headers is not None, f"request_headers dropped for {body}"


# ---------------------------------------------------------------------------
# OData pagination
# ---------------------------------------------------------------------------


class TestPaginateOdata:
    """OData nextLink pagination with SSRF validation."""

    def test_follows_next_link(self, client: DataverseClient, transport: MockTransport) -> None:
        """Pagination follows nextLink across multiple pages."""
        next_url = f"{ENV_URL}/api/data/v9.2/accounts?$skiptoken=abc"
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": 1}],
                    "@odata.nextLink": next_url,
                }
            )
        )
        transport.add_response(_make_json_response({"value": [{"id": 2}]}))

        with patch(
            "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
            return_value=_make_ssrf_safe(next_url),
        ):
            pages = list(client.paginate_odata(f"{ENV_URL}/api/data/v9.2/accounts"))

        assert len(pages) == 2
        assert [dict(r) for r in pages[0].rows] == [{"id": 1}]
        assert [dict(r) for r in pages[1].rows] == [{"id": 2}]

    def test_repeated_next_link_is_refused_after_it_was_followed(self, client: DataverseClient, transport: MockTransport) -> None:
        next_url = f"{ENV_URL}/api/data/v9.2/accounts?$skiptoken=repeat"
        transport.add_response(_make_json_response({"value": [{"id": 1}], "@odata.nextLink": next_url}))
        transport.add_response(_make_json_response({"value": [{"id": 2}], "@odata.nextLink": next_url}))

        with pytest.raises(DataverseClientError, match="already followed in this read") as exc_info:
            list(client.paginate_odata(f"{ENV_URL}/api/data/v9.2/accounts"))

        assert exc_info.value.error_category == "repeated_next_link"
        assert len(transport.requests) == 2

    def test_one_hundred_distinct_pages_are_followed(self, client: DataverseClient, transport: MockTransport) -> None:
        base_url = f"{ENV_URL}/api/data/v9.2/accounts"
        for page_number in range(1, 101):
            body: dict[str, Any] = {"value": [{"id": page_number}]}
            if page_number < 100:
                body["@odata.nextLink"] = f"{base_url}?page={page_number + 1}"
            transport.add_response(_make_json_response(body))

        pages = list(client.paginate_odata(base_url))

        assert [dict(page.rows[0])["id"] for page in pages] == list(range(1, 101))
        assert len(transport.requests) == 100

    def test_ssrf_rejection_on_cross_host_next_link(self, client: DataverseClient, transport: MockTransport) -> None:
        """nextLink pointing to a different host is rejected before credentials are sent."""
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": 1}],
                    "@odata.nextLink": "https://evil.com/steal-data",
                }
            )
        )
        with pytest.raises(DataverseClientError, match="not on the configured environment's https origin") as exc_info:
            # Consume the iterator to trigger the SSRF check
            list(client.paginate_odata(f"{ENV_URL}/api/data/v9.2/accounts"))
        assert exc_info.value.error_category == "ssrf_rejected"

    def test_ssrf_ip_pinning_failure(self, client: DataverseClient, transport: MockTransport) -> None:
        """nextLink failing IP-pinning validation is rejected."""
        first_url = f"{ENV_URL}/api/data/v9.2/accounts"
        next_url = f"{ENV_URL}/api/data/v9.2/accounts?$skiptoken=abc"
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": 1}],
                    "@odata.nextLink": next_url,
                }
            )
        )

        with (
            patch(
                "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
                side_effect=[_make_ssrf_safe(first_url), SSRFBlockedError("DNS rebinding detected", kind="blocked_range")],
            ),
            pytest.raises(DataverseClientError, match="IP-pinning SSRF validation") as exc_info,
        ):
            list(client.paginate_odata(first_url))
        assert exc_info.value.request_url == next_url
        assert len(transport.requests) == 1

    def test_ssrf_ip_pinning_failure_message_fingerprints_url(self, client: DataverseClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """The IP-pinning rejection message persists via error_data['message'] —
        the embedded URL must be fingerprinted, not raw (elspeth-3f583950c1)."""
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "dataverse-test-key")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
        hostile = f"{ENV_URL}/api/data/v9.2/accounts?sig=RAW_MSG_SECRET&$skiptoken=abc"

        with (
            patch(
                "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
                side_effect=SSRFBlockedError("DNS rebinding detected", kind="blocked_range"),
            ),
            pytest.raises(DataverseClientError) as excinfo,
        ):
            client._validate_url_ssrf(hostile)

        message = str(excinfo.value)
        assert "RAW_MSG_SECRET" not in message
        assert "myorg.crm.dynamics.com" in message
        assert excinfo.value.request_url == hostile  # attribute keeps the raw value for callers

    def test_no_hostname_rejection_message_fingerprints_url(self, client: DataverseClient, monkeypatch: pytest.MonkeyPatch) -> None:
        """A hostname-less URL rejection must not embed raw query secrets."""
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "dataverse-test-key")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
        hostile = "https:///steal?sig=RAW_MSG_SECRET"

        with pytest.raises(DataverseClientError) as excinfo:
            client._validate_url_ssrf(hostile)

        assert "RAW_MSG_SECRET" not in str(excinfo.value)

    def test_pre_request_ssrf_rejection_carries_request_context(self, client: DataverseClient) -> None:
        """A rejected candidate URL retains its audit URL and safe headers."""
        url = f"{ENV_URL}/api/data/v9.2/accounts?fetchXml=%3Cfetch%3E%3C/fetch%3E"

        with (
            patch(
                "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
                side_effect=SSRFBlockedError("DNS rebinding detected", kind="blocked_range"),
            ),
            pytest.raises(DataverseClientError) as exc_info,
        ):
            client.get_page(url)

        error = exc_info.value
        assert error.error_category == "ssrf_rejected"
        assert error.request_url == url
        assert error.request_headers is not None
        assert error.request_headers["Accept"] == "application/json"
        auth_value = error.request_headers.get("Authorization")
        if auth_value is not None:
            assert auth_value.startswith("<fingerprint:")

    def test_single_page_no_next_link(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(_make_json_response({"value": [{"id": 1}]}))
        pages = list(client.paginate_odata(f"{ENV_URL}/api/data/v9.2/accounts"))
        assert len(pages) == 1


# ---------------------------------------------------------------------------
# Empty-page guard
# ---------------------------------------------------------------------------


class TestEmptyPageGuard:
    """3 consecutive empty pages triggers termination."""

    def test_three_consecutive_empty_pages_error(self, client: DataverseClient, transport: MockTransport) -> None:
        next1 = f"{ENV_URL}/api/data/v9.2/accounts?p=2"
        next2 = f"{ENV_URL}/api/data/v9.2/accounts?p=3"
        next3 = f"{ENV_URL}/api/data/v9.2/accounts?p=4"
        transport.add_response(_make_json_response({"value": [], "@odata.nextLink": next1}))
        transport.add_response(_make_json_response({"value": [], "@odata.nextLink": next2}))
        transport.add_response(_make_json_response({"value": [], "@odata.nextLink": next3}))

        with patch(
            "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
            side_effect=lambda url, **kw: _make_ssrf_safe(url),
        ):
            pages = client.paginate_odata(f"{ENV_URL}/api/data/v9.2/accounts")
            current_page = next(pages)
            current_page = next(pages)
            current_page = next(pages)
            with pytest.raises(DataverseClientError, match="3 consecutive empty pages") as exc_info:
                next(pages)

        error = exc_info.value
        assert not current_page.rows
        assert error.error_category == "empty_page_guard"
        assert error.request_url == current_page.request_url
        assert error.request_headers == current_page.request_headers
        assert error.status_code == current_page.status_code
        assert error.latency_ms == current_page.latency_ms

    def test_a_third_empty_page_without_a_next_link_is_the_last(self, client: DataverseClient, transport: MockTransport) -> None:
        for page in (2, 3):
            transport.add_response(_make_json_response({"value": [], "@odata.nextLink": f"{ENV_URL}/api/data/v9.2/accounts?p={page}"}))
        transport.add_response(_make_json_response({"value": []}))
        with patch(
            "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
            side_effect=lambda url, **kw: _make_ssrf_safe(url),
        ):
            assert len(list(client.paginate_odata(f"{ENV_URL}/api/data/v9.2/accounts"))) == 3

    @pytest.mark.parametrize(
        ("more", "cookie", "expected"), [(False, "c", False), (None, "c", True), (True, None, True), (None, None, False)]
    )
    def test_a_cookie_announces_more_only_without_a_word_on_more_records(
        self, client: DataverseClient, transport: MockTransport, more: bool | None, cookie: str | None, expected: bool
    ) -> None:
        body: dict[str, object] = {"value": []}
        if more is not None:
            body["@Microsoft.Dynamics.CRM.morerecords"] = more
        if cookie is not None:
            body["@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"] = _fetchxml_paging_annotation(cookie)
        transport.add_response(_make_json_response(body))
        with patch(
            "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
            side_effect=lambda url, **kw: _make_ssrf_safe(url),
        ):
            assert client.get_page(f"{ENV_URL}/api/data/v9.2/accounts").announces_more is expected

    def test_non_empty_page_resets_counter(self, client: DataverseClient, transport: MockTransport) -> None:
        """A non-empty page resets the consecutive empty counter."""
        next1 = f"{ENV_URL}/api/data/v9.2/accounts?p=2"
        next2 = f"{ENV_URL}/api/data/v9.2/accounts?p=3"
        # Page 1: empty
        transport.add_response(_make_json_response({"value": [], "@odata.nextLink": next1}))
        # Page 2: non-empty (resets counter)
        transport.add_response(_make_json_response({"value": [{"id": 1}], "@odata.nextLink": next2}))
        # Page 3: empty but only 1 consecutive, and no next link -> done
        transport.add_response(_make_json_response({"value": []}))

        with patch(
            "elspeth.plugins.infrastructure.clients.dataverse.validate_url_for_ssrf",
            side_effect=lambda url, **kw: _make_ssrf_safe(url),
        ):
            pages = list(client.paginate_odata(f"{ENV_URL}/api/data/v9.2/accounts"))

        assert len(pages) == 3


# ---------------------------------------------------------------------------
# FetchXML pagination with paging cookie injection
# ---------------------------------------------------------------------------


def _fetchxml_paging_annotation(cookie: str) -> str:
    """Wrap a paging cookie the way Dataverse returns it: a <cookie> element
    whose pagingcookie attribute holds the cookie URL-encoded twice."""
    twice = urllib.parse.quote(urllib.parse.quote(cookie, safe=""), safe="")
    return f'<cookie pagenumber="2" pagingcookie="{twice}" istracking="False" />'


@pytest.mark.parametrize("status", [200, 204, 205])
@pytest.mark.parametrize("paging", ["odata", "fetchxml", "probe"])
def test_empty_second_get_refused(client: DataverseClient, transport: MockTransport, paging: str, status: int) -> None:
    url = f"{ENV_URL}/api/data/v9.2/contacts"
    first: dict[str, object] = {"value": [{"id": 1}]}
    if paging == "odata":
        first["@odata.nextLink"] = f"{url}?page=2"
        pages = client.paginate_odata(url)
    else:
        if paging == "fetchxml":
            first["@Microsoft.Dynamics.CRM.morerecords"] = True
            first["@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"] = _fetchxml_paging_annotation("<cookie/>")
        pages = client.paginate_fetchxml("contacts", '<fetch count="1"><entity name="contact"/></fetch>')
    transport.add_response(_make_json_response(first))
    transport.add_response(_make_empty_response(status))

    assert list(next(pages).rows) == [{"id": 1}]
    with pytest.raises(DataverseClientError, match=f"HTTP {status} with no body") as raised:
        next(pages)
    error = raised.value
    assert error.status_code == status and not error.retryable
    assert error.error_category == "protocol_error" and error.latency_ms is not None
    assert [request.method for request in transport.requests] == ["GET", "GET"]
    second = transport.requests[1].url
    assert error.request_url == f"{url}?{second.query.decode('ascii')}"
    assert error.request_headers is not None and error.request_headers["Accept"] == "application/json"
    if paging == "odata":
        assert second.params["page"] == "2"
    else:
        fetch = ET.fromstring(second.params["fetchXml"])
        assert fetch.attrib["page"] == "2"
        assert ("paging-cookie" in fetch.attrib) == (paging == "fetchxml")


@pytest.mark.parametrize(("paging", "number"), [("odata", 1), ("odata", 2), ("fetchxml", 1), ("fetchxml", 2), ("probe", 2)])
@pytest.mark.parametrize(
    "body",
    [
        pytest.param({}, id="empty"),
        pytest.param({"@odata.context": "x"}, id="context"),
        pytest.param({"error": {"code": "0x1", "message": "busy"}}, id="error"),
        pytest.param({"MARK-7k": 1, "error": {"code": "MARK-7e", "message": "MARK-7f"}}, id="marked"),
    ],
)
def test_page_without_value(
    client: DataverseClient, transport: MockTransport, monkeypatch: pytest.MonkeyPatch, paging: str, number: int, body: dict[str, object]
) -> None:
    url = f"{ENV_URL}/api/data/v9.2/contacts"
    monkeypatch.setattr(client, "_limiter", SimpleNamespace(acquire=lambda: None))
    first: dict[str, object] = {"value": [{"id": 1}]}
    if paging == "odata":
        first["@odata.nextLink"] = f"{url}?page=2"
        pages = client.paginate_odata(url, annotations=("OData.Community.Display.V1.FormattedValue",))
    else:
        if paging == "fetchxml":
            first["@Microsoft.Dynamics.CRM.morerecords"] = True
            first["@Microsoft.Dynamics.CRM.fetchxmlpagingcookie"] = _fetchxml_paging_annotation("<cookie/>")
        pages = client.paginate_fetchxml("contacts", '<fetch count="1"><entity name="contact"/></fetch>')
    if number == 2:
        transport.add_response(_make_json_response(first))
        assert list(next(pages).rows) == [{"id": 1}]
    transport.add_response(_make_json_response(body))

    with member_call_timing() as measurements, pytest.raises(DataverseClientError) as raised:
        next(pages)
    error = raised.value
    assert error.retryable is False
    assert error.error_category == "protocol_error"
    assert error.status_code == 200
    assert f"page {number} returned HTTP 200 without a 'value' array" in str(error)
    for marker in ("MARK-7k", "MARK-7e", "MARK-7f"):
        assert marker not in str(error) and marker not in repr(error.args)
    assert error.latency_ms is not None and error.limiter_wait_ms is not None
    assert measurements.total == MemberCallTiming(error.latency_ms, error.limiter_wait_ms, (200,))
    assert [request.method for request in transport.requests] == ["GET"] * number
    request = transport.requests[-1]
    assert error.request_url == ENV_URL + request.url.raw_path.decode("ascii")
    assert error.request_headers == fingerprint_headers({**client.get_auth_headers(), "Prefer": request.headers["Prefer"]})
    if paging == "probe":
        fetch = ET.fromstring(request.url.params["fetchXml"])
        assert fetch.attrib["page"] == "2" and "paging-cookie" not in fetch.attrib


def test_missing_value_stops_before_next_link(client: DataverseClient, transport: MockTransport) -> None:
    url = f"{ENV_URL}/api/data/v9.2/contacts"
    transport.add_response(_make_json_response({"@odata.nextLink": f"{url}?page=2"}))
    transport.add_response(_make_json_response({"value": []}))
    with pytest.raises(DataverseClientError, match=r"page 1.*without a 'value' array"):
        list(client.paginate_odata(url))
    assert len(transport.requests) == 1


@pytest.mark.parametrize("paging", ["odata", "fetchxml"])
@pytest.mark.parametrize("rows", [[], [{}]], ids=["empty-page", "empty-row"])
def test_page_preserves_rows(client: DataverseClient, transport: MockTransport, paging: str, rows: list[dict[str, object]]) -> None:
    transport.add_response(_make_json_response({"value": rows}))
    if paging == "odata":
        pages = client.paginate_odata(f"{ENV_URL}/api/data/v9.2/contacts")
    else:
        pages = client.paginate_fetchxml("contacts", '<fetch count="2"><entity name="contact"/></fetch>')
    (page,) = pages
    assert list(page.rows) == rows


class TestPaginateFetchxml:
    """FetchXML paging cookie injection via ElementTree."""

    def test_single_page_fetchxml(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": 1}],
                    "@Microsoft.Dynamics.CRM.morerecords": False,
                }
            )
        )
        fetch_xml = '<fetch count="50"><entity name="account"/></fetch>'
        pages = list(client.paginate_fetchxml("accounts", fetch_xml))
        assert len(pages) == 1

    def test_paging_cookie_injection(self, client: DataverseClient, transport: MockTransport) -> None:
        """Paging cookie is injected into FetchXML via ElementTree (not string concat)."""
        cookie_value = _fetchxml_paging_annotation("<cookie page='1'/>")
        # Page 1
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": 1}],
                    "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": cookie_value,
                    "@Microsoft.Dynamics.CRM.morerecords": True,
                }
            )
        )
        # Page 2 (last)
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": 2}],
                    "@Microsoft.Dynamics.CRM.morerecords": False,
                }
            )
        )

        fetch_xml = '<fetch count="50"><entity name="account"/></fetch>'
        pages = list(client.paginate_fetchxml("accounts", fetch_xml))
        assert len(pages) == 2

        # Verify second request URL contains fetchXml with paging-cookie attribute
        second_request = transport.requests[1]
        url_parts = urllib.parse.urlparse(str(second_request.url))
        query_params = urllib.parse.parse_qs(url_parts.query)
        fetch_param = query_params["fetchXml"][0]
        assert "paging-cookie" in fetch_param
        assert 'page="2"' in fetch_param

    def test_paging_cookie_with_xml_metacharacters(self, client: DataverseClient, transport: MockTransport) -> None:
        """Cookie containing XML metacharacters (<>&'") is safely injected via ET."""
        # Cookie with XML metacharacters that would break string interpolation
        raw_cookie = '<cookie page="1" attr="a&b<c>d"/>'
        encoded_cookie = _fetchxml_paging_annotation(raw_cookie)

        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": 1}],
                    "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": encoded_cookie,
                    "@Microsoft.Dynamics.CRM.morerecords": True,
                }
            )
        )
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": 2}],
                    "@Microsoft.Dynamics.CRM.morerecords": False,
                }
            )
        )

        fetch_xml = '<fetch count="50"><entity name="account"/></fetch>'
        # This must not raise — ET handles escaping
        pages = list(client.paginate_fetchxml("accounts", fetch_xml))
        assert len(pages) == 2
        query = urllib.parse.parse_qs(urllib.parse.urlparse(str(transport.requests[1].url)).query)
        assert ET.fromstring(query["fetchXml"][0]).get("paging-cookie") == raw_cookie

    def test_invalid_fetchxml_root_element(self, client: DataverseClient, transport: MockTransport) -> None:
        """Non-<fetch> root element is rejected."""
        cookie_value = urllib.parse.quote("<cookie page='1'/>")
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": 1}],
                    "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": cookie_value,
                    "@Microsoft.Dynamics.CRM.morerecords": True,
                }
            )
        )

        bad_xml = '<query count="50"><entity name="account"/></query>'
        with pytest.raises(DataverseClientError, match="root element must be <fetch>"):
            list(client.paginate_fetchxml("accounts", bad_xml))

    def test_malformed_fetchxml_parse_error(self, client: DataverseClient, transport: MockTransport) -> None:
        """Malformed XML raises DataverseClientError."""
        cookie_value = urllib.parse.quote("<cookie/>")
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": 1}],
                    "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": cookie_value,
                    "@Microsoft.Dynamics.CRM.morerecords": True,
                }
            )
        )

        bad_xml = "<fetch><unclosed"
        with pytest.raises(DataverseClientError, match="Failed to parse FetchXML"):
            list(client.paginate_fetchxml("accounts", bad_xml))

    def test_paging_cookie_without_morerecords_crashes_fetchxml_pagination(self, client: DataverseClient, transport: MockTransport) -> None:
        """A paging cookie with morerecords absent is a contradictory page.

        The documented final page omits BOTH annotations (absent morerecords
        means end of results); a cookie alone matches no documented shape.
        """
        transport.add_response(
            _make_json_response(
                {
                    "value": [],
                    # No @Microsoft.Dynamics.CRM.morerecords, but a cookie — anomaly
                    "@Microsoft.Dynamics.CRM.fetchxmlpagingcookie": urllib.parse.quote("<cookie/>"),
                }
            )
        )

        fetch_xml = '<fetch count="50"><entity name="account"/></fetch>'
        pages = client.paginate_fetchxml("accounts", fetch_xml)
        current_page = next(pages)
        with pytest.raises(DataverseClientError, match=r"paging cookie but no.*morerecords") as exc_info:
            next(pages)

        error = exc_info.value
        assert not current_page.rows
        assert error.error_category == "protocol_violation"
        assert error.request_url == current_page.request_url
        assert error.request_headers == current_page.request_headers
        assert error.status_code == current_page.status_code
        assert error.latency_ms == current_page.latency_ms

    def test_more_records_without_paging_cookie_preserves_page_context(
        self,
        client: DataverseClient,
        transport: MockTransport,
    ) -> None:
        transport.add_response(
            _make_json_response(
                {
                    "value": [],
                    "@Microsoft.Dynamics.CRM.morerecords": True,
                }
            )
        )

        fetch_xml = '<fetch count="50"><entity name="account"/></fetch>'
        pages = client.paginate_fetchxml("accounts", fetch_xml)
        current_page = next(pages)
        with pytest.raises(DataverseClientError, match="no paging cookie") as exc_info:
            next(pages)

        error = exc_info.value
        assert not current_page.rows
        assert error.error_category == "protocol_violation"
        assert error.request_url == current_page.request_url
        assert error.request_headers == current_page.request_headers
        assert error.status_code == current_page.status_code
        assert error.latency_ms == current_page.latency_ms


# ---------------------------------------------------------------------------
# Retry-After cap enforcement
# ---------------------------------------------------------------------------


class TestRetryAfterCap:
    """Retry-After header cap enforcement."""

    def test_retry_after_at_cap_is_retryable(self, client: DataverseClient, transport: MockTransport) -> None:
        """Retry-After equal to cap is still retryable."""
        transport.add_response(httpx.Response(status_code=429, headers={"retry-after": "60"}, text=""))
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is True

    def test_retry_after_just_above_cap_non_retryable(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(httpx.Response(status_code=429, headers={"retry-after": "60.1"}, text=""))
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is False

    def test_custom_retry_after_cap(self, transport: MockTransport) -> None:
        """Custom retry_after_cap is respected."""
        c = DataverseClient(
            environment_url=ENV_URL,
            credential=FakeCredential(),  # type: ignore[arg-type]  # test fake
            retry_after_cap=10.0,
        )
        c._client.close()
        c._client = httpx.Client(transport=transport, timeout=30.0)

        transport.add_response(httpx.Response(status_code=429, headers={"retry-after": "15"}, text=""))
        with pytest.raises(DataverseClientError) as exc_info:
            c.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is False


# ---------------------------------------------------------------------------
# Connection / timeout errors
# ---------------------------------------------------------------------------


class TestConnectionErrors:
    """Network-level errors are retryable."""

    def test_timeout_is_retryable(self, client: DataverseClient) -> None:

        class TimeoutTransport(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                raise httpx.TimeoutException("timed out")

        client._client.close()
        client._client = httpx.Client(transport=TimeoutTransport(), timeout=30.0)

        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is True
        assert "timed out" in str(exc_info.value)

    def test_timeout_carries_request_url(self, client: DataverseClient) -> None:
        """Regression: errors must carry the actual failing URL for audit trail."""

        class TimeoutTransport(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                raise httpx.TimeoutException("timed out")

        client._client.close()
        client._client = httpx.Client(transport=TimeoutTransport(), timeout=30.0)

        url = f"{ENV_URL}/api/data/v9.2/accounts?$top=100"
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(url)
        assert exc_info.value.request_url == url
        assert exc_info.value.request_headers is not None

    def test_connect_error_is_retryable(self, client: DataverseClient) -> None:
        class ConnectErrorTransport(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                raise httpx.ConnectError("connection refused")

        client._client.close()
        client._client = httpx.Client(transport=ConnectErrorTransport(), timeout=30.0)

        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert exc_info.value.retryable is True

    @pytest.mark.parametrize("status", [302, 400])
    @pytest.mark.parametrize("last", ["https://u:canary-value@c.example/", "https://c.example/?token=canary-value"])
    @pytest.mark.parametrize("first", ["https://b.example/x", "https://b.example/x#part"])
    def test_each_field_is_judged_by_itself(
        self, client: DataverseClient, transport: MockTransport, first: str, last: str, status: int
    ) -> None:
        transport.add_response(httpx.Response(status, headers=[("location", first), ("location", last)]))
        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert "canary-value" not in repr((str(exc_info.value), vars(exc_info.value)))
        assert ("https://b.example/x, https://" in str(exc_info.value)) is (status == 302)

    @pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError])
    def test_error_text_has_the_recorded_address(self, client: DataverseClient, error: type[httpx.TransportError]) -> None:
        def fail(_: httpx.Request) -> httpx.Response:
            raise error("line b'x: https://u:canary-value@c.example/a'")

        client._client.close()
        client._client = httpx.Client(transport=httpx.MockTransport(fail), timeout=30.0)

        with pytest.raises(DataverseClientError) as exc_info:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert "https://c.example/a" in str(exc_info.value) and "canary-value" not in str(exc_info.value)

    @pytest.mark.parametrize("peer", ["none", "no_tls", "closes_after_the_request"])
    def test_only_a_write_that_never_had_a_connection_is_reported_as_unsent(
        self, client: DataverseClient, monkeypatch: pytest.MonkeyPatch, peer: str
    ) -> None:
        """The real transport against a real socket, so that httpx itself names the failure."""
        received: list[bytes] = []
        listener = socket.create_server(("127.0.0.1", 0))
        port = listener.getsockname()[1]

        def answer() -> None:
            connection, _ = listener.accept()
            with connection:
                received.append(connection.recv(65536))

        server = threading.Thread(target=answer, daemon=True)
        if peer == "none":
            listener.close()
        else:
            server.start()
        scheme = "https" if peer == "no_tls" else "http"
        monkeypatch.setattr(client, "_validate_url_ssrf", lambda _url: _make_ssrf_safe(f"{scheme}://127.0.0.1:{port}/contacts"))
        client._client.close()
        client._client = deadline_bound_client(timeout=5.0)
        try:
            with member_call_timing() as measurements, pytest.raises(DataverseClientError) as raised:
                client.upsert(f"{ENV_URL}/api/data/v9.2/contacts", {"name": "the value"})
        finally:
            client._client.close()
            if peer != "none":
                server.join(timeout=5.0)
                listener.close()

        may_have_left = peer == "closes_after_the_request"
        assert isinstance(raised.value, DataverseNotConnected) is not may_have_left
        assert measurements.total.nothing_was_sent is not may_have_left
        assert (measurements.total.unsent, measurements.total.statuses) == ((0, (None,)) if may_have_left else (1, ()))
        assert (b"PATCH /contacts" in b"".join(received)) is may_have_left

    def test_a_write_refused_by_its_last_check_is_reported_as_unsent(self, client: DataverseClient, transport: MockTransport) -> None:
        def refuse() -> None:
            raise RuntimeError("the lease is lost")

        with member_call_timing() as measurements, pytest.raises(RuntimeError, match="lease is lost"):
            client.upsert(f"{ENV_URL}/api/data/v9.2/contacts", {}, before_send=refuse)
        assert transport.requests == []
        assert measurements.total == MemberCallTiming(unsent=1)


# ---------------------------------------------------------------------------
# Upsert (PATCH)
# ---------------------------------------------------------------------------


class TestUpsert:
    """PATCH upsert operation."""

    @pytest.mark.parametrize("status", [200, 204, 205])
    def test_upsert_no_content(self, client: DataverseClient, transport: MockTransport, status: int) -> None:
        transport.add_response(_make_empty_response(status))
        page = client.upsert(
            f"{ENV_URL}/api/data/v9.2/accounts(key=val)",
            {"name": "test"},
        )
        assert len(page.rows) == 0
        assert page.status_code == status
        assert page.more_records is None

        # Verify it was a PATCH request
        assert transport.requests[0].method == "PATCH"

    def test_upsert_with_return_representation(self, client: DataverseClient, transport: MockTransport) -> None:
        transport.add_response(_make_json_response({"id": 42, "name": "test"}))
        page = client.upsert(
            f"{ENV_URL}/api/data/v9.2/accounts(key=val)",
            {"name": "test"},
        )
        assert [dict(r) for r in page.rows] == [{"id": 42, "name": "test"}]


# ---------------------------------------------------------------------------
# Auth headers
# ---------------------------------------------------------------------------


class TestAuthHeaders:
    """Credential token injection into requests."""

    @pytest.mark.parametrize("token", ["", b"sample"], ids=["empty", "bytes"])
    def test_bearer_requires_nonempty_text_before_dns(
        self, client: DataverseClient, monkeypatch: pytest.MonkeyPatch, token: object
    ) -> None:
        monkeypatch.setattr(client._credential, "get_token", lambda *_: SimpleNamespace(token=token))
        with (
            patch.object(client, "_validate_url_ssrf", side_effect=AssertionError("DNS reached before token admission")),
            pytest.raises(DataverseClientError) as raised,
        ):
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert raised.value.error_category == InvalidHTTPHeaderValue.code
        assert raised.value.latency_ms is None

    @pytest.mark.parametrize("phase", ["credential", "request_hook", "accepted"])
    def test_header_admission_preserves_wait_and_counts_only_sends(
        self, client: DataverseClient, transport: MockTransport, monkeypatch: pytest.MonkeyPatch, phase: str
    ) -> None:
        now = 0.0
        url = f"{ENV_URL}/api/data/v9.2/accounts"

        def acquire() -> None:
            nonlocal now
            now += 0.25

        def prepare(request: httpx.Request) -> None:
            nonlocal now
            now += 0.125
            if phase == "request_hook":
                request.headers["X-Test"] = "example\tvalue"

        if phase == "credential":
            monkeypatch.setattr(client._credential, "get_token", lambda *_: SimpleNamespace(token="example\tvalue"))
        monkeypatch.setattr(client, "_limiter", SimpleNamespace(acquire=acquire))
        monkeypatch.setattr(time, "perf_counter", lambda: now)
        transport.add_response(_make_empty_response())
        client._client.close()
        with (
            deadline_bound_client(timeout=1.0, transport=transport, event_hooks={"request": [prepare]}) as guarded,
            member_call_timing() as measurements,
        ):
            client._client = guarded
            if phase == "accepted":
                assert client.upsert(url, {}).status_code == 204
                assert [request.method for request in transport.requests] == ["PATCH"]
                assert measurements.total == MemberCallTiming(latency_ms=125.0, limiter_wait_ms=250.0, statuses=(204,))
            else:
                with pytest.raises(DataverseHeaderRefusal) as raised:
                    client.upsert(url, {})
                error = raised.value
                assert str(error) == InvalidHTTPHeaderValue.message and error.error_category == InvalidHTTPHeaderValue.code
                assert not error.retryable and error.request_url == url and error.status_code is None
                assert error.latency_ms is None and error.limiter_wait_ms == 250.0
                if phase == "credential":
                    assert error.request_headers == dataverse_request_headers()
                else:
                    assert error.request_headers == fingerprint_headers(
                        {"Authorization": "Bearer fake-token-123", **dataverse_request_headers()}
                    )
                assert transport.requests == []
                # The token failed before the send. The transport's own refusal is stored as such and is not counted.
                assert measurements.total == MemberCallTiming(limiter_wait_ms=250.0, unsent=int(phase == "credential"))

    @pytest.mark.parametrize("token", ["fake-token-123", "two words"])
    def test_bearer_token_in_headers(
        self, client: DataverseClient, transport: MockTransport, monkeypatch: pytest.MonkeyPatch, token: str
    ) -> None:
        monkeypatch.setattr(client._credential, "get_token", lambda *_: SimpleNamespace(token=token))
        transport.add_response(_make_json_response({"value": []}))
        client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")

        request = transport.requests[0]
        assert request.headers["authorization"] == f"Bearer {token}"
        assert request.headers["odata-version"] == "4.0"


# ---------------------------------------------------------------------------
# Rate limiter integration
# ---------------------------------------------------------------------------


class TestRateLimiter:
    """Rate limiter is called before each request."""

    @pytest.mark.parametrize("status", [200, 400])
    def test_page_wait_is_separate_from_transport(self, client: DataverseClient, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
        now = 0.0

        def acquire(*, timeout: float | None = None) -> None:
            nonlocal now
            if timeout is not None and timeout < 32.0:
                raise TimeoutError("transport timeout leaked into limiter")
            now += 32.0

        @contextmanager
        def stream(*_args: Any, **_kwargs: Any) -> Iterator[httpx.Response]:
            nonlocal now
            now += 0.125
            yield _make_json_response({"value": []}, status_code=status)

        monkeypatch.setattr(time, "perf_counter", lambda: now)
        monkeypatch.setattr(client, "_limiter", SimpleNamespace(acquire=acquire))
        monkeypatch.setattr(client._client, "stream", stream)
        url = f"{ENV_URL}/api/data/v9.2/accounts"
        result: DataversePageResponse | DataverseClientError
        if status == 400:
            with pytest.raises(DataverseClientError) as raised:
                client.get_page(url)
            result = raised.value
        else:
            result = client.get_page(url)
        assert (result.latency_ms, result.limiter_wait_ms) == (125.0, 32000.0)

    def test_rate_limiter_called(self, transport: MockTransport) -> None:
        acquire_calls = []

        class FakeLimiter:
            def acquire(self, *, timeout: float | None = None) -> None:
                assert timeout is None
                acquire_calls.append(True)

        c = DataverseClient(
            environment_url=ENV_URL,
            credential=FakeCredential(),  # type: ignore[arg-type]  # test fake
            limiter=FakeLimiter(),  # type: ignore[arg-type]
        )
        c._client.close()
        c._client = httpx.Client(transport=transport, timeout=30.0)

        transport.add_response(_make_json_response({"value": []}))
        c.get_page(f"{ENV_URL}/api/data/v9.2/accounts")

        assert len(acquire_calls) == 1

    def test_limiter_refusal_precedes_authentication(
        self, client: DataverseClient, transport: MockTransport, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(**_kwargs: Any) -> None:
            raise LimiterWaitExceeded("dataverse_source", 1.25)

        monkeypatch.setattr(client, "_limiter", SimpleNamespace(acquire=refuse))
        monkeypatch.setattr(client, "_auth_headers", lambda: pytest.fail("unexpected credential acquisition"))
        with pytest.raises(DataverseClientError) as raised:
            client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert raised.value.error_category == "limiter_wait_exceeded"
        assert not raised.value.retryable and raised.value.status_code is None
        assert raised.value.latency_ms is None and raised.value.limiter_wait_ms is not None
        assert raised.value.request_headers is not None and "Authorization" not in raised.value.request_headers
        assert transport.requests == []

    def test_no_rate_limiter(self, client: DataverseClient, transport: MockTransport) -> None:
        """No limiter configured — should not raise."""
        transport.add_response(_make_json_response({"value": []}))
        result = client.get_page(f"{ENV_URL}/api/data/v9.2/accounts")
        assert result.limiter_wait_ms is None


# ---------------------------------------------------------------------------
# DataverseClientError attributes
# ---------------------------------------------------------------------------


class TestDataverseClientError:
    """Error object attribute coverage."""

    def test_error_attributes(self) -> None:
        err = DataverseClientError(
            "test error",
            retryable=True,
            status_code=500,
            latency_ms=42.5,
        )
        assert str(err) == "test error"
        assert err.retryable is True
        assert err.status_code == 500
        assert err.latency_ms == 42.5

    def test_error_defaults(self) -> None:
        err = DataverseClientError("minimal", retryable=False)
        assert err.status_code is None
        assert err.latency_ms is None


# ---------------------------------------------------------------------------
# Bug fix: bearer token fingerprinted before DTO storage (elspeth-7aa72f1ce2)
# ---------------------------------------------------------------------------


class TestBearerTokenFingerprinting:
    """Verify raw bearer tokens are fingerprinted in the client, not the source."""

    def test_request_headers_fingerprinted_in_response(self, transport: MockTransport, client: DataverseClient) -> None:
        """DataversePageResponse.request_headers must NOT contain raw bearer token.

        In production (FINGERPRINT_KEY set): Authorization becomes <fingerprint:{hmac}>.
        In dev mode (ALLOW_RAW_SECRETS=true): Authorization is removed entirely.
        Both are acceptable — raw token is NOT acceptable.
        """
        transport.add_response(_make_json_response({"value": [{"id": "1"}]}))
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")

        auth_value = page.request_headers.get("Authorization")
        if auth_value is not None:
            # Header present — must be fingerprinted, not raw
            assert auth_value.startswith("<fingerprint:"), (
                f"Authorization header present but not fingerprinted: {auth_value!r}. "
                f"Expected '<fingerprint:...>' format or header removal."
            )
        # If header is absent, dev mode removed it — also acceptable

    def test_request_headers_fingerprinted_on_204(self, transport: MockTransport, client: DataverseClient) -> None:
        """204 No Content path also fingerprints headers."""
        transport.add_response(_make_empty_response(204))
        page = client.upsert(f"{ENV_URL}/api/data/v9.2/contacts(42)", {"name": "test"})

        auth_value = page.request_headers.get("Authorization")
        if auth_value is not None:
            assert auth_value.startswith("<fingerprint:"), f"Authorization header present but not fingerprinted on 204 path: {auth_value!r}"

    def test_request_url_captured(self, transport: MockTransport, client: DataverseClient) -> None:
        """DataversePageResponse captures the actual request URL."""
        url = f"{ENV_URL}/api/data/v9.2/contacts?$top=10"
        transport.add_response(_make_json_response({"value": [{"id": "1"}]}))
        page = client.get_page(url)

        assert page.request_url == url


# ---------------------------------------------------------------------------
# Bug fix: value array item type validation (elspeth-1abc0d36d2)
# ---------------------------------------------------------------------------


class TestValueArrayTypeValidation:
    """Verify non-dict items in value array are rejected at Tier 3 boundary."""

    def test_string_item_rejected(self, transport: MockTransport, client: DataverseClient) -> None:
        """String element in value array raises DataverseClientError."""
        transport.add_response(_make_json_response({"value": [{"id": "1"}, "not-a-dict"]}))
        with pytest.raises(DataverseClientError, match=r"value\[1\].*str"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")

    def test_int_item_rejected(self, transport: MockTransport, client: DataverseClient) -> None:
        """Integer element in value array raises DataverseClientError."""
        transport.add_response(_make_json_response({"value": [42]}))
        with pytest.raises(DataverseClientError, match=r"value\[0\].*int"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")

    def test_null_item_rejected(self, transport: MockTransport, client: DataverseClient) -> None:
        """null element in value array raises DataverseClientError."""
        transport.add_response(_make_json_response({"value": [None]}))
        with pytest.raises(DataverseClientError, match=r"value\[0\].*NoneType"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")

    def test_nested_list_item_rejected(self, transport: MockTransport, client: DataverseClient) -> None:
        """Nested list element in value array raises DataverseClientError."""
        transport.add_response(_make_json_response({"value": [[1, 2, 3]]}))
        with pytest.raises(DataverseClientError, match=r"value\[0\].*list"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")

    def test_valid_dict_items_accepted(self, transport: MockTransport, client: DataverseClient) -> None:
        """All-dict value array passes validation."""
        transport.add_response(_make_json_response({"value": [{"id": "1"}, {"id": "2"}]}))
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert len(page.rows) == 2

    def test_empty_value_array_accepted(self, transport: MockTransport, client: DataverseClient) -> None:
        """Empty value array passes validation (no items to check)."""
        transport.add_response(_make_json_response({"value": []}))
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert len(page.rows) == 0


# ---------------------------------------------------------------------------
# Bug fix: request_url tracked per page (elspeth-fafd21248c)
# ---------------------------------------------------------------------------


class TestRequestUrlTracking:
    """Verify paginated responses carry the actual URL fetched, not the initial URL."""

    def test_paginated_pages_carry_correct_urls(self, transport: MockTransport, client: DataverseClient) -> None:
        """Each page in paginated iteration carries its own request_url."""
        initial_url = f"{ENV_URL}/api/data/v9.2/contacts"
        next_url = f"{ENV_URL}/api/data/v9.2/contacts?$skiptoken=abc123"

        # Page 1: has nextLink
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "1"}],
                    "@odata.nextLink": next_url,
                }
            )
        )
        # Page 2: no nextLink (last page)
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "2"}],
                }
            )
        )

        # Patch SSRF validation since nextLink domain check requires DNS
        with patch.object(
            client,
            "_validate_url_ssrf",
            side_effect=lambda url: _make_ssrf_safe(url),
        ):
            pages = list(client.paginate_odata(initial_url))

        assert len(pages) == 2
        assert pages[0].request_url == initial_url
        assert pages[1].request_url == next_url


# ---------------------------------------------------------------------------
# Bug fix: bool(more_records_raw) coercion (elspeth-6fea320491)
# ---------------------------------------------------------------------------


class TestMoreRecordsTier3Parsing:
    """Tier 3 boundary: morerecords must be parsed explicitly, not via bool()."""

    def test_string_false_is_false(self, transport: MockTransport, client: DataverseClient) -> None:
        """String 'false' must parse as False, not bool('false') == True."""
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "1"}],
                    "@Microsoft.Dynamics.CRM.morerecords": "false",
                }
            )
        )
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert page.more_records is False

    def test_string_true_is_true(self, transport: MockTransport, client: DataverseClient) -> None:
        """String 'true' must parse as True."""
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "1"}],
                    "@Microsoft.Dynamics.CRM.morerecords": "true",
                }
            )
        )
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert page.more_records is True

    @pytest.mark.parametrize("value,expected", [("False", False), ("TRUE", True), ("fAlSe", False)])
    def test_string_case_insensitive(self, transport: MockTransport, client: DataverseClient, value: str, expected: bool) -> None:
        """Mixed-case strings are accepted case-insensitively."""
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "1"}],
                    "@Microsoft.Dynamics.CRM.morerecords": value,
                }
            )
        )
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert page.more_records is expected

    def test_bool_true_accepted(self, transport: MockTransport, client: DataverseClient) -> None:
        """JSON boolean true passes through directly."""
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "1"}],
                    "@Microsoft.Dynamics.CRM.morerecords": True,
                }
            )
        )
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert page.more_records is True

    def test_bool_false_accepted(self, transport: MockTransport, client: DataverseClient) -> None:
        """JSON boolean false passes through directly."""
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "1"}],
                    "@Microsoft.Dynamics.CRM.morerecords": False,
                }
            )
        )
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert page.more_records is False

    def test_unexpected_string_rejected(self, transport: MockTransport, client: DataverseClient) -> None:
        """Non-boolean string like 'yes' is rejected."""
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "1"}],
                    "@Microsoft.Dynamics.CRM.morerecords": "yes",
                }
            )
        )
        with pytest.raises(DataverseClientError, match="unexpected string value"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")

    def test_integer_rejected(self, transport: MockTransport, client: DataverseClient) -> None:
        """Integer type for morerecords is rejected."""
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "1"}],
                    "@Microsoft.Dynamics.CRM.morerecords": 1,
                }
            )
        )
        with pytest.raises(DataverseClientError, match="unexpected type"):
            client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")

    def test_absent_records_none(self, transport: MockTransport, client: DataverseClient) -> None:
        """When morerecords absent, more_records is None (absence recorded, not inferred)."""
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "1"}],
                    # No @Microsoft.Dynamics.CRM.morerecords
                }
            )
        )
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert page.more_records is None

    def test_absent_with_next_link_still_none(self, transport: MockTransport, client: DataverseClient) -> None:
        """Even with nextLink present, absent morerecords is None — no inference."""
        next_url = f"{ENV_URL}/api/data/v9.2/contacts?$skiptoken=abc"
        transport.add_response(
            _make_json_response(
                {
                    "value": [{"id": "1"}],
                    # No @Microsoft.Dynamics.CRM.morerecords
                    "@odata.nextLink": next_url,
                }
            )
        )
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert page.more_records is None  # Absence is absence, nextLink is separate


# ---------------------------------------------------------------------------
# Bug fix: response headers filtered for sensitive data (elspeth-443f57c78d)
# ---------------------------------------------------------------------------


class TestResponseHeaderFiltering:
    """Sensitive response headers must be stripped before DTO storage."""

    def test_set_cookie_stripped(self, transport: MockTransport, client: DataverseClient) -> None:
        """Set-Cookie must not appear in DataversePageResponse.headers."""
        transport.add_response(
            _make_json_response(
                {"value": [{"id": "1"}]},
                headers={"Set-Cookie": "session=abc123; Path=/; HttpOnly"},
            )
        )
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert "set-cookie" not in {k.lower() for k in page.headers}

    def test_www_authenticate_stripped(self, transport: MockTransport, client: DataverseClient) -> None:
        """WWW-Authenticate must not appear in DataversePageResponse.headers."""
        transport.add_response(
            _make_json_response(
                {"value": [{"id": "1"}]},
                headers={"WWW-Authenticate": "Bearer realm=dataverse"},
            )
        )
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert "www-authenticate" not in {k.lower() for k in page.headers}

    def test_safe_headers_preserved(self, transport: MockTransport, client: DataverseClient) -> None:
        """Non-sensitive headers like content-type are preserved."""
        transport.add_response(
            _make_json_response(
                {"value": [{"id": "1"}]},
                headers={
                    "x-ms-request-id": "req-123",
                    "Set-Cookie": "session=secret",
                },
            )
        )
        page = client.get_page(f"{ENV_URL}/api/data/v9.2/contacts")
        assert any(k.lower() == "x-ms-request-id" for k in page.headers)
        assert "set-cookie" not in {k.lower() for k in page.headers}

    def test_204_response_headers_also_filtered(self, transport: MockTransport, client: DataverseClient) -> None:
        """Empty response (204) path also filters headers."""
        transport.add_response(
            httpx.Response(
                status_code=204,
                text="",
                headers={"Set-Cookie": "session=abc123"},
            )
        )
        page = client.upsert(f"{ENV_URL}/api/data/v9.2/contacts(42)", {"name": "test"})
        assert "set-cookie" not in {k.lower() for k in page.headers}
