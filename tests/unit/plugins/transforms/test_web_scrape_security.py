"""Security tests for WebScrapeTransform (SSRF prevention).

Tests the complete SSRF-safe pipeline:
1. validate_url_for_ssrf() validates URL and pins IP
2. get_ssrf_safe() connects to the pinned IP
3. Redirects are independently validated at each hop
"""

import socket
import urllib.parse
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import respx

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.audit import Call
from elspeth.contracts.call_mode import ReplaySSRFRequest
from elspeth.contracts.coordination import WorkerMembershipToken
from elspeth.contracts.enums import CallEffect, RunMode
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.scheduler import TokenWorkItem
from elspeth.contracts.schema_contract import PipelineRow
from elspeth.contracts.token_usage import UNKNOWN_TOKEN_USAGE, TokenUsage
from elspeth.core.security.web import SSRFSafeRequest
from elspeth.plugins.transforms.web_scrape import WebScrapeTransform
from elspeth.testing import make_pipeline_row
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.mock_audit import mock_item_audit_authority


class _RecordedCall:
    def __init__(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self.args = args
        self.kwargs = kwargs

    def __getitem__(self, index: int) -> Any:
        return (self.args, self.kwargs)[index]


class _RecordCallRecorder:
    def __init__(self) -> None:
        self.calls: list[_RecordedCall] = []

    @property
    def call_args(self) -> _RecordedCall | None:
        return self.calls[-1] if self.calls else None

    def __call__(
        self,
        *,
        member_token: WorkerMembershipToken,
        work_item: TokenWorkItem,
        state_id: str,
        call_index: int,
        call_type: CallType,
        status: CallStatus,
        request_data: Any,
        response_data: Any | None = None,
        error: Any | None = None,
        latency_ms: float | None = None,
        effect_class: object = None,
        limiter_wait_ms: float | None = None,
        request_ref: str | None = None,
        response_ref: str | None = None,
        approved_prompt_artifact_hash: str | None = None,
        token_usage: TokenUsage = UNKNOWN_TOKEN_USAGE,
        source_call_id: str | None = None,
        call_id: str | None = None,
        created_at: datetime | None = None,
    ) -> Call:
        assert token_usage == UNKNOWN_TOKEN_USAGE
        assert source_call_id is None
        kwargs = {
            "state_id": state_id,
            "call_index": call_index,
            "call_type": call_type,
            "status": status,
            "request_data": request_data,
            "response_data": response_data,
            "error": error,
            "latency_ms": latency_ms,
            "limiter_wait_ms": limiter_wait_ms,
            "request_ref": request_ref,
            "response_ref": response_ref,
            "approved_prompt_artifact_hash": approved_prompt_artifact_hash,
            "token_usage": token_usage,
            "call_id": call_id,
            "created_at": created_at,
        }
        self.calls.append(_RecordedCall((), kwargs))
        return Call(
            effect_class=CallEffect.READS,
            settled_at=created_at if created_at is not None else datetime.now(UTC),
            call_id=call_id if call_id is not None else f"test-call-{len(self.calls)}",
            call_index=call_index,
            call_type=call_type,
            status=status,
            request_hash="test-request-hash",
            created_at=created_at if created_at is not None else datetime.now(UTC),
            state_id=state_id,
            request_ref=request_ref or "test-request-ref-hash",
            response_hash="test-response-hash" if response_data is not None else None,
            response_ref=response_ref or ("test-response-ref-hash" if response_data is not None else None),
            latency_ms=latency_ms,
            limiter_wait_ms=limiter_wait_ms,
            approved_prompt_artifact_hash=approved_prompt_artifact_hash,
        )


class _AuditWriterDouble:
    def __init__(self) -> None:
        self._call_index = 0
        self.record_call = _RecordCallRecorder()

    begin_call = begin_recording

    def allocate_call_index(self, state_id: str, *, member_token: WorkerMembershipToken, work_item: TokenWorkItem) -> int:
        call_index = self._call_index
        self._call_index += 1
        return call_index

    def store_payload(self, data: bytes) -> str:
        return "test-processed-hash"


class _RateLimitRegistryDouble:
    def get_limiter(self, service_name: str) -> None:
        return None


class _PayloadStoreDouble:
    def store(self, data: bytes) -> str:
        return "test-processed-hash"


class _HTTPClientDouble:
    def __init__(self, response: httpx.Response | None = None) -> None:
        self.response = response
        self.closed = False
        self.stream_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __enter__(self) -> "_HTTPClientDouble":
        return self

    def __exit__(self, *_args: Any) -> bool:
        return False

    def stream(self, *args: Any, **kwargs: Any) -> Any:
        self.stream_calls.append((args, kwargs))
        assert self.response is not None
        return nullcontext(self.response)

    def close(self) -> None:
        self.closed = True


def _mock_getaddrinfo(ip: str) -> Any:
    """Create a mock getaddrinfo that returns the given IP."""
    is_ipv6 = ":" in ip

    def _getaddrinfo(
        host: str,
        port: Any,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> list[tuple[Any, ...]]:
        if is_ipv6:
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip, 0, 0, 0))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    return _getaddrinfo


@pytest.fixture
def transform(mock_ctx):
    t = WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "page_content",
            "fingerprint_field": "page_fingerprint",
            "http": {
                "abuse_contact": "test@example.com",
                "scraping_reason": "Security testing",
            },
        }
    )
    t.on_start(mock_ctx)
    return t


@pytest.fixture
def mock_ctx():
    """Create PluginContext with required attributes for security testing."""
    ctx = PluginContext(
        run_id="test-run-456",
        **mock_item_audit_authority("test-run-456"),
        config={},
        landscape=_AuditWriterDouble(),
        payload_store=_PayloadStoreDouble(),
        rate_limit_registry=_RateLimitRegistryDouble(),
        state_id="state-123",
    )

    return ctx


def test_ssrf_blocks_file_scheme(transform, mock_ctx):
    """file:// URLs should be blocked."""
    result = transform.process(make_pipeline_row({"url": "file:///etc/passwd"}), mock_ctx)

    assert result.status == "error"
    assert result.reason["error_type"] == "SSRFBlockedError"
    assert result.reason["cause"] == "forbidden_scheme"
    # The refused URL is row data: the reason never repeats it (C3).
    assert "/etc/passwd" not in repr(result.reason)


def test_ssrf_blocks_private_ip(transform, mock_ctx):
    """Private IPs should be blocked."""
    with patch("socket.getaddrinfo", _mock_getaddrinfo("192.168.1.1")):
        result = transform.process(make_pipeline_row({"url": "https://internal.example.com"}), mock_ctx)

        assert result.status == "error"
        assert result.reason["error_type"] == "SSRFBlockedError"
        # Neither the row's host nor the address it resolved to is persisted (C3).
        assert "internal.example.com" not in repr(result.reason)
        assert "192.168.1.1" not in repr(result.reason)


def test_dns_failure_reason_does_not_name_the_host(transform, mock_ctx):
    """An unresolvable row host routes value-free: the host is row data (C3)."""
    with patch("socket.getaddrinfo", side_effect=socket.gaierror(-2, "Name or service not known")):
        result = transform.process(make_pipeline_row({"url": "https://sntlhost-h9.invalid/x"}), mock_ctx)

    assert result.status == "error"
    assert result.reason["reason"] == "validation_failed"
    assert result.reason["cause"] == "dns_failed"
    assert result.reason["error"] == "the row's URL host could not be resolved"
    assert "sntlhost" not in repr(result.reason)


def test_ssrf_blocks_loopback(transform, mock_ctx):
    """Loopback IPs should be blocked."""
    with patch("socket.getaddrinfo", _mock_getaddrinfo("127.0.0.1")):
        result = transform.process(make_pipeline_row({"url": "http://localhost/admin"}), mock_ctx)

        assert result.status == "error"
        assert result.reason["error_type"] == "SSRFBlockedError"


def test_ssrf_blocks_cloud_metadata(transform, mock_ctx):
    """Cloud metadata endpoints should be blocked."""
    with patch("socket.getaddrinfo", _mock_getaddrinfo("169.254.169.254")):
        result = transform.process(
            make_pipeline_row({"url": "http://metadata.google.internal/computeMetadata/v1/"}),
            mock_ctx,
        )

        assert result.status == "error"
        assert result.reason["error_type"] == "SSRFBlockedError"


def test_web_scrape_replay_uses_archived_pin_without_dns(transform, mock_ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.transforms.web_scrape as web_scrape_module

    url = "https://example.com/image"
    captured: list[SSRFSafeRequest] = []

    class _ReplaySession:
        mode = RunMode.REPLAY

        def replay_ssrf_request(self, **_kwargs: Any) -> ReplaySSRFRequest:
            return ReplaySSRFRequest(url, "93.184.216.34", "example.com", 443, "/image", "https", "example.com")

    def _dns_forbidden(*_args: Any, **_kwargs: Any) -> object:
        raise AssertionError("DNS validation called during replay")

    monkeypatch.setattr(web_scrape_module, "validate_url_for_ssrf", _dns_forbidden)
    response = httpx.Response(
        200,
        content=b"binary",
        headers={"content-type": "image/png"},
        request=httpx.Request("GET", "https://93.184.216.34/image"),
    )

    def _fetch(safe: SSRFSafeRequest, _ctx: object, *args: object, **kwargs: object) -> tuple[httpx.Response, str, None]:
        captured.append(safe)
        return response, url, None

    monkeypatch.setattr(transform, "_fetch_url", _fetch)
    mock_ctx.call_mode_session = _ReplaySession()
    mock_ctx.run_mode = RunMode.REPLAY
    mock_ctx.replay_from = "source-run"
    result = transform.process(make_pipeline_row({"url": url}), mock_ctx)

    assert result.status == "error"
    assert result.reason["reason"] == "non_text_content_type"
    assert captured[0].resolved_ip == "93.184.216.34"


@respx.mock
def test_web_scrape_post_audits_the_sent_json_body(mock_ctx) -> None:
    endpoint = respx.post("https://93.184.216.34:443/search").mock(
        return_value=httpx.Response(200, text="found", headers={"content-type": "text/plain"})
    )
    transform = WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "method": "POST",
            "request_json_field": "query",
            "format": "raw",
            "http": {"abuse_contact": "test@example.com", "scraping_reason": "Public data search"},
        }
    )
    transform.on_start(mock_ctx)
    with patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")):
        result = transform.process(make_pipeline_row({"url": "https://example.com/search", "query": {"term": "found"}}), mock_ctx)

    assert result.status == "success"
    assert endpoint.call_count == 1
    calls = mock_ctx.landscape.record_call.calls
    assert len(calls) == 1
    request = calls[0].kwargs["request_data"].to_dict()
    assert request["method"] == "POST"
    assert request["json"] == {"term": "found"}
    assert request["resolved_ip"] == "93.184.216.34"


def test_web_scrape_post_verify_preflight_binds_body_before_dns(mock_ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.transforms.web_scrape as web_scrape_module

    url = "https://example.com/search"
    preflight: list[dict[str, Any]] = []

    class _VerifySession:
        mode = RunMode.VERIFY

        def replay_ssrf_request(self, **_kwargs: Any) -> ReplaySSRFRequest:
            return ReplaySSRFRequest(url, "93.184.216.34", "example.com", 443, "/search", "https", "example.com")

        def preflight_verify_http_request(self, *, request_data: dict[str, Any], **_kwargs: Any) -> None:
            preflight.append(request_data)
            raise RuntimeError("stop after preflight")

    def _dns_forbidden(*_args: Any, **_kwargs: Any) -> object:
        raise AssertionError("DNS called before POST body preflight")

    monkeypatch.setattr(web_scrape_module, "validate_url_for_ssrf", _dns_forbidden)
    transform = WebScrapeTransform(
        {
            "schema": {"mode": "observed"},
            "url_field": "url",
            "content_field": "content",
            "fingerprint_field": "fingerprint",
            "method": "POST",
            "request_json_field": "query",
            "format": "raw",
            "http": {"abuse_contact": "test@example.com", "scraping_reason": "Public data search"},
        }
    )
    transform.on_start(mock_ctx)
    mock_ctx.call_mode_session = _VerifySession()
    mock_ctx.run_mode = RunMode.VERIFY
    mock_ctx.replay_from = "source-run"

    with pytest.raises(RuntimeError, match="stop after preflight"):
        transform.process(make_pipeline_row({"url": url, "query": {"term": "found"}}), mock_ctx)

    assert len(preflight) == 1
    assert preflight[0]["method"] == "POST"
    assert preflight[0]["json"] == {"term": "found"}
    assert "resolved_ip" not in preflight[0]


@respx.mock
def test_ssrf_allows_public_ip(transform, mock_ctx):
    """Public IPs should be allowed (request goes to pinned IP)."""
    # Mock the IP-based URL that get_ssrf_safe() will actually request
    respx.get("https://93.184.216.34:443/page").mock(return_value=httpx.Response(200, text="<html>Content</html>"))

    with patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page"}), mock_ctx)

        assert result.status == "success"


# ============================================================================
# DNS Rebinding Prevention Tests
# ============================================================================


@respx.mock
def test_connection_uses_validated_ip(transform, mock_ctx):
    """Verify the actual HTTP request goes to the validated IP, not re-resolved hostname.

    This is the core DNS rebinding test: even if an attacker could change
    DNS between validation and connection, get_ssrf_safe() connects to the
    IP that was validated, not a re-resolved IP.
    """
    # The request should go to the pinned IP (93.184.216.34), NOT to example.com
    ip_route = respx.get("https://93.184.216.34:443/page").mock(return_value=httpx.Response(200, text="<html>Safe</html>"))
    # If httpx re-resolves DNS, it would hit the hostname route instead
    hostname_route = respx.get("https://example.com/page").mock(return_value=httpx.Response(200, text="<html>Unsafe</html>"))

    with patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page"}), mock_ctx)

    assert result.status == "success"
    assert ip_route.called, "Request should go to pinned IP, not hostname"
    assert not hostname_route.called, "Request should NOT re-resolve DNS to hostname"


# ============================================================================
# Audit Trail Tests
# ============================================================================


@respx.mock
def test_resolved_ip_recorded_in_audit(transform, mock_ctx):
    """Audit trail should record the resolved IP for forensic traceability."""
    respx.get("https://93.184.216.34:443/page").mock(return_value=httpx.Response(200, text="<html>Content</html>"))

    with patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")):
        transform.process(make_pipeline_row({"url": "https://example.com/page"}), mock_ctx)

    # Check that record_call was invoked with resolved_ip in request_data
    record_call_args = mock_ctx.landscape.record_call.call_args
    assert record_call_args is not None, "record_call should have been called"
    request_data = record_call_args.kwargs.get("request_data") or record_call_args[1].get("request_data")
    assert request_data.to_dict()["resolved_ip"] == "93.184.216.34"


# ============================================================================
# Contract Propagation Tests
# ============================================================================


@respx.mock
def test_contract_includes_output_fields(transform, mock_ctx):
    """Output contract must include content_field, fingerprint_field, and fetch_* fields.

    P2 bug: WebScrapeTransform returned success without contract, causing executor
    to build contract from output_schema (which is same as input_schema). New fields
    were not accessible under FIXED schema mode.
    """
    respx.get("https://93.184.216.34:443/page").mock(return_value=httpx.Response(200, text="<html>Content</html>"))

    with patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page"}), mock_ctx)

        assert result.status == "success"
        # Contract MUST be provided so executor can use it (now inside PipelineRow)
        assert isinstance(result.row, PipelineRow), "TransformResult must include PipelineRow with contract for new fields"

        # Contract must include all output fields
        field_names = {f.normalized_name for f in result.row.contract.fields}

        # Input field should be preserved
        assert "url" in field_names

        # New operational fields from transform must be in contract
        assert "page_content" in field_names, "content_field must be in output contract"
        assert "page_fingerprint" in field_names, "fingerprint_field must be in output contract"
        assert "fetch_status" in field_names, "fetch_status must be in output contract"
        assert "fetch_url_final" in field_names, "fetch_url_final must be in output contract"
        assert "fetch_url_final_ip" in field_names, "fetch_url_final_ip must be in output contract"
        # Hash fields are audit-only (in success_reason["metadata"]) — not in row contract
        assert "fetch_request_hash" not in field_names, "fetch_request_hash is audit-only, must not be in row contract"
        assert "fetch_response_raw_hash" not in field_names, "fetch_response_raw_hash is audit-only, must not be in row contract"
        assert "fetch_response_processed_hash" not in field_names, (
            "fetch_response_processed_hash is audit-only, must not be in row contract"
        )


@respx.mock
def test_contract_field_types_are_correct(transform, mock_ctx):
    """Output contract fields should have correct types inferred from values."""
    respx.get("https://93.184.216.34:443/page").mock(return_value=httpx.Response(200, text="<html>Content</html>"))

    with patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")):
        result = transform.process(make_pipeline_row({"url": "https://example.com/page"}), mock_ctx)

        assert isinstance(result.row, PipelineRow)

        # Get field contracts by name
        field_by_name = {f.normalized_name: f for f in result.row.contract.fields}

        # Check types for operational fields in the row
        assert field_by_name["page_content"].python_type is str
        assert field_by_name["page_fingerprint"].python_type is str
        assert field_by_name["fetch_status"].python_type is int
        assert field_by_name["fetch_url_final"].python_type is str
        assert field_by_name["fetch_url_final_ip"].python_type is str
        # Hash fields are audit-only — they live in success_reason["metadata"], not in the row


# ===========================================================================
# allowed_hosts end-to-end tests
# ===========================================================================


class TestAllowedHostsEndToEnd:
    """End-to-end tests for allowed_hosts config through the transform."""

    @pytest.fixture
    def allowed_loopback_transform(self, mock_ctx):
        """Transform with allowed_hosts: ["127.0.0.0/8"]."""
        t = WebScrapeTransform(
            {
                "schema": {"mode": "observed"},
                "url_field": "url",
                "content_field": "page_content",
                "fingerprint_field": "page_fingerprint",
                "http": {
                    "abuse_contact": "test@example.com",
                    "scraping_reason": "Testing allowed_hosts",
                    "allowed_hosts": ["127.0.0.0/8"],
                },
            }
        )
        t.on_start(mock_ctx)
        return t

    @pytest.fixture
    def allow_private_transform(self, mock_ctx):
        """Transform with allowed_hosts: allow_private."""
        t = WebScrapeTransform(
            {
                "schema": {"mode": "observed"},
                "url_field": "url",
                "content_field": "page_content",
                "fingerprint_field": "page_fingerprint",
                "http": {
                    "abuse_contact": "test@example.com",
                    "scraping_reason": "Testing allow_private",
                    "allowed_hosts": "allow_private",
                },
            }
        )
        t.on_start(mock_ctx)
        return t

    @respx.mock
    def test_loopback_allowed_with_config(self, allowed_loopback_transform, mock_ctx):
        """Loopback succeeds when explicitly allowed."""
        respx.get("http://127.0.0.1:80/page").mock(return_value=httpx.Response(200, text="<html>Local content</html>"))
        with patch("socket.getaddrinfo", _mock_getaddrinfo("127.0.0.1")):
            result = allowed_loopback_transform.process(make_pipeline_row({"url": "http://localhost/page"}), mock_ctx)
        assert result.status == "success"

    def test_non_allowed_private_still_blocked(self, allowed_loopback_transform, mock_ctx):
        """192.168.x.x still blocked when only 127.0.0.0/8 is allowed."""
        with patch("socket.getaddrinfo", _mock_getaddrinfo("192.168.1.1")):
            result = allowed_loopback_transform.process(make_pipeline_row({"url": "http://internal.example.com/page"}), mock_ctx)
        assert result.status == "error"
        assert result.reason["error_type"] == "SSRFBlockedError"

    def test_unapproved_row_origin_refused_before_dns(self, mock_ctx):
        transform = WebScrapeTransform(
            {
                "schema": {"mode": "observed"},
                "url_field": "url",
                "content_field": "page_content",
                "fingerprint_field": "page_fingerprint",
                "http": {
                    "abuse_contact": "ops@example.com",
                    "scraping_reason": "test",
                    "allowed_origins": ["https://example.gov.au"],
                },
            }
        )
        transform.on_start(mock_ctx)
        with patch("socket.getaddrinfo") as resolve:
            result = transform.process(make_pipeline_row({"url": "https://attacker.test/search?term=private"}), mock_ctx)
        resolve.assert_not_called()
        assert result.status == "error"
        assert result.reason["cause"] == "origin_not_allowed"
        assert "attacker" not in str(result.reason)

    def test_cloud_metadata_blocked_with_allow_private(self, allow_private_transform, mock_ctx):
        """Cloud metadata always blocked even with allow_private."""
        with patch("socket.getaddrinfo", _mock_getaddrinfo("169.254.169.254")):
            result = allow_private_transform.process(make_pipeline_row({"url": "http://metadata.internal/latest"}), mock_ctx)
        assert result.status == "error"
        assert result.reason["error_type"] == "SSRFBlockedError"

    @respx.mock
    def test_public_ip_still_works_with_default(self, transform, mock_ctx):
        """Default (public_only) still allows public IPs — regression check."""
        respx.get("https://93.184.216.34:443/page").mock(return_value=httpx.Response(200, text="<html>Content</html>"))
        with patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")):
            result = transform.process(make_pipeline_row({"url": "https://example.com/page"}), mock_ctx)
        assert result.status == "success"


# ===========================================================================
# Redirect chain behavior tests (design doc requirement)
# ===========================================================================


class TestRedirectAllowedRangesBehavior:
    """Behavioral redirect tests with allowed_ranges active.

    Required by the design doc (2026-03-10-allowed-hosts-design.md):
    1. Redirect to allowed private IP succeeds
    2. Redirect to non-allowed private IP raises SSRFBlockedError
    3. Redirect to always-blocked IP (cloud metadata) despite allow_private raises SSRFBlockedError
    """

    @pytest.fixture
    def allowed_loopback_transform(self, mock_ctx):
        """Transform with allowed_hosts: ["127.0.0.0/8"]."""
        t = WebScrapeTransform(
            {
                "schema": {"mode": "observed"},
                "url_field": "url",
                "content_field": "page_content",
                "fingerprint_field": "page_fingerprint",
                "http": {
                    "abuse_contact": "test@example.com",
                    "scraping_reason": "Testing redirect allowed_hosts",
                    "allowed_hosts": ["127.0.0.0/8"],
                },
            }
        )
        t.on_start(mock_ctx)
        return t

    @pytest.fixture
    def allow_private_transform(self, mock_ctx):
        """Transform with allowed_hosts: allow_private."""
        t = WebScrapeTransform(
            {
                "schema": {"mode": "observed"},
                "url_field": "url",
                "content_field": "page_content",
                "fingerprint_field": "page_fingerprint",
                "http": {
                    "abuse_contact": "test@example.com",
                    "scraping_reason": "Testing allow_private redirects",
                    "allowed_hosts": "allow_private",
                },
            }
        )
        t.on_start(mock_ctx)
        return t

    def test_redirect_to_allowed_private_ip_succeeds(self, allowed_loopback_transform, mock_ctx):
        """Redirect chain where hop targets an allowed private IP — must succeed."""
        from elspeth.core.security.web import SSRFSafeRequest

        initial_safe = SSRFSafeRequest(
            original_url="http://example.com/start",
            resolved_ip="93.184.216.34",
            host_header="example.com",
            port=80,
            path="/start",
            scheme="http",
            bare_hostname="example.com",
        )
        redirect_safe = SSRFSafeRequest(
            original_url="http://localhost/redirected",
            resolved_ip="127.0.0.1",
            host_header="localhost",
            port=80,
            path="/redirected",
            scheme="http",
            bare_hostname="localhost",
        )

        with (
            patch(
                "elspeth.plugins.transforms.web_scrape.validate_url_for_ssrf",
                return_value=initial_safe,
            ),
            patch(
                "elspeth.plugins.infrastructure.clients.http.validate_url_for_ssrf",
                return_value=redirect_safe,
            ),
            patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient") as httpx_client_factory,
        ):
            initial_response = httpx.Response(
                301,
                headers={"location": "http://localhost/redirected"},
                request=httpx.Request("GET", "http://93.184.216.34:80/start"),
            )
            hop_response = httpx.Response(
                200,
                text="<html>Local content</html>",
                request=httpx.Request("GET", "http://127.0.0.1:80/redirected"),
            )
            httpx_client_factory.side_effect = [
                _HTTPClientDouble(),
                _HTTPClientDouble(initial_response),
                _HTTPClientDouble(hop_response),
            ]

            result = allowed_loopback_transform.process(make_pipeline_row({"url": "http://example.com/start"}), mock_ctx)

        assert result.status == "success"
        assert result.row["fetch_url_final"] == "http://localhost/redirected"
        assert result.row["fetch_url_final_ip"] == "127.0.0.1"

    def test_redirect_final_url_is_redacted_before_persistence(self, allowed_loopback_transform, mock_ctx, monkeypatch):
        """A redirect's credentials and secret query values never reach the row.

        ``fetch_url_final`` is PERSISTED — onto the row and through it into the
        audit trail — and the redirect target is attacker-influenced. Matches
        blob_fetch's hardening (7e8840bad) and file_fetch. The sibling test
        above pins a plain ``http://localhost/redirected``, which
        ``fingerprint_url`` returns unchanged; this one supplies the shape
        where redaction is observable.
        """

        from elspeth.core.security.web import SSRFSafeRequest

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "web-scrape-test-key")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
        hostile_final = "http://alice:password@localhost/redirected?sig=FINAL_SECRET&view=full#fragment-secret"

        initial_safe = SSRFSafeRequest(
            original_url="http://example.com/start",
            resolved_ip="93.184.216.34",
            host_header="example.com",
            port=80,
            path="/start",
            scheme="http",
            bare_hostname="example.com",
        )
        redirect_safe = SSRFSafeRequest(
            original_url=hostile_final,
            resolved_ip="127.0.0.1",
            host_header="localhost",
            port=80,
            path="/redirected",
            scheme="http",
            bare_hostname="localhost",
        )

        with (
            patch(
                "elspeth.plugins.transforms.web_scrape.validate_url_for_ssrf",
                return_value=initial_safe,
            ),
            patch(
                "elspeth.plugins.infrastructure.clients.http.validate_url_for_ssrf",
                return_value=redirect_safe,
            ),
            patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient") as httpx_client_factory,
        ):
            initial_response = httpx.Response(
                301,
                headers={"location": hostile_final},
                request=httpx.Request("GET", "http://93.184.216.34:80/start"),
            )
            hop_response = httpx.Response(
                200,
                text="<html>Local content</html>",
                request=httpx.Request("GET", "http://127.0.0.1:80/redirected"),
            )
            httpx_client_factory.side_effect = [
                _HTTPClientDouble(),
                _HTTPClientDouble(initial_response),
                _HTTPClientDouble(hop_response),
            ]

            result = allowed_loopback_transform.process(make_pipeline_row({"url": "http://example.com/start"}), mock_ctx)

        assert result.status == "success"
        persisted = result.row["fetch_url_final"]
        parsed = urllib.parse.urlsplit(persisted)
        # The reachable defect is a secret query value / fragment persisting: the
        # SSRF validator already rejects userinfo on every hop, so the fragment
        # and fingerprint assertions carry the mutation signal — keep them first.
        assert parsed.fragment == ""
        assert urllib.parse.parse_qs(parsed.query)["sig"][0].startswith("<fingerprint:")
        # A non-sensitive parameter survives, so this is redaction, not blanking.
        assert urllib.parse.parse_qs(parsed.query)["view"] == ["full"]
        # Defence-in-depth: userinfo could only arrive here past the validator,
        # but if it ever does, it must not persist.
        assert parsed.username is None
        assert parsed.password is None
        assert "password" not in persisted
        assert "FINAL_SECRET" not in persisted
        assert "fragment-secret" not in persisted

    def test_redirect_to_non_allowed_private_ip_blocked(self, allowed_loopback_transform, mock_ctx):
        """Redirect chain where hop targets a non-allowed private IP — must block."""
        from elspeth.core.security.web import SSRFBlockedError, SSRFSafeRequest

        initial_safe = SSRFSafeRequest(
            original_url="http://example.com/start",
            resolved_ip="93.184.216.34",
            host_header="example.com",
            port=80,
            path="/start",
            scheme="http",
            bare_hostname="example.com",
        )

        with (
            patch(
                "elspeth.plugins.transforms.web_scrape.validate_url_for_ssrf",
                return_value=initial_safe,
            ),
            patch(
                "elspeth.plugins.infrastructure.clients.http.validate_url_for_ssrf",
                side_effect=SSRFBlockedError("Blocked IP range: 192.168.1.1", kind="blocked_range"),
            ),
            patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient") as httpx_client_factory,
        ):
            initial_response = httpx.Response(
                301,
                headers={"location": "http://192.168.1.1/internal"},
                request=httpx.Request("GET", "http://93.184.216.34:80/start"),
            )
            httpx_client_factory.side_effect = [_HTTPClientDouble(), _HTTPClientDouble(initial_response)]

            result = allowed_loopback_transform.process(make_pipeline_row({"url": "http://example.com/start"}), mock_ctx)

        assert result.status == "error"
        assert "SSRFBlockedError" in result.reason.get("error_type", "")

    def test_redirect_to_cloud_metadata_blocked_even_allow_private(self, allow_private_transform, mock_ctx):
        """Redirect to always-blocked IP (cloud metadata) despite allow_private — must block."""
        from elspeth.core.security.web import SSRFBlockedError, SSRFSafeRequest

        initial_safe = SSRFSafeRequest(
            original_url="http://example.com/start",
            resolved_ip="93.184.216.34",
            host_header="example.com",
            port=80,
            path="/start",
            scheme="http",
            bare_hostname="example.com",
        )

        with (
            patch(
                "elspeth.plugins.transforms.web_scrape.validate_url_for_ssrf",
                return_value=initial_safe,
            ),
            patch(
                "elspeth.plugins.infrastructure.clients.http.validate_url_for_ssrf",
                side_effect=SSRFBlockedError("Always-blocked IP range: 169.254.169.254", kind="always_blocked_range"),
            ),
            patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient") as httpx_client_factory,
        ):
            initial_response = httpx.Response(
                301,
                headers={"location": "http://169.254.169.254/latest/meta-data/"},
                request=httpx.Request("GET", "http://93.184.216.34:80/start"),
            )
            httpx_client_factory.side_effect = [_HTTPClientDouble(), _HTTPClientDouble(initial_response)]

            result = allow_private_transform.process(make_pipeline_row({"url": "http://example.com/start"}), mock_ctx)

        assert result.status == "error"
        assert "SSRFBlockedError" in result.reason.get("error_type", "")


class TestErrorPathURLRedaction:
    """Error paths never name the request URL (elspeth-600360c72e, C3).

    The URL is row data (the url_field value): it stays in the row carrier and
    the recorded call. Every string built here persists to transform_errors /
    node_states / payload-store blobs, so no reason and no exception message
    may carry any part of it — not its secrets, and not its host or path
    either. Mirrors blob_fetch's redaction tests.
    """

    SECRET_URL = "https://example.com/hop?sig=ERRPATH_SIG_SECRET&view=full#ERRFRAG_SECRET"

    @pytest.fixture(autouse=True)
    def _fingerprint_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "web-scrape-test-key")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

    def _make_transform(self, mock_ctx, *, max_body_bytes: int | None = None) -> WebScrapeTransform:
        http_config: dict[str, Any] = {
            "abuse_contact": "test@example.com",
            "scraping_reason": "Security testing",
        }
        if max_body_bytes is not None:
            http_config["max_body_bytes"] = max_body_bytes
        t = WebScrapeTransform(
            {
                "schema": {"mode": "observed"},
                "url_field": "url",
                "content_field": "page_content",
                "fingerprint_field": "page_fingerprint",
                "http": http_config,
            }
        )
        t.on_start(mock_ctx)
        return t

    def _assert_no_url(self, text: str) -> None:
        assert "ERRPATH_SIG_SECRET" not in text
        assert "ERRFRAG_SECRET" not in text
        assert "example.com" not in text
        assert "/hop" not in text

    @respx.mock
    def test_http_status_error_reason_redacts_url_secrets(self, mock_ctx):
        respx.route(host="104.18.27.120").mock(return_value=httpx.Response(404))
        transform = self._make_transform(mock_ctx)

        with patch("socket.getaddrinfo", _mock_getaddrinfo("104.18.27.120")):
            result = transform.process(make_pipeline_row({"url": self.SECRET_URL}), mock_ctx)

        assert result.status == "error"
        assert result.reason["error_type"] == "NotFoundError"
        self._assert_no_url(repr(result.reason))

    @respx.mock
    def test_retryable_error_message_redacts_url_secrets(self, mock_ctx):
        from elspeth.plugins.transforms.web_scrape_errors import ServerError

        respx.route(host="104.18.27.120").mock(return_value=httpx.Response(500))
        transform = self._make_transform(mock_ctx)

        with patch("socket.getaddrinfo", _mock_getaddrinfo("104.18.27.120")), pytest.raises(ServerError) as exc_info:
            transform.process(make_pipeline_row({"url": self.SECRET_URL}), mock_ctx)

        self._assert_no_url(str(exc_info.value))

    @respx.mock
    def test_network_error_message_redacts_url_secrets(self, mock_ctx):
        from elspeth.plugins.transforms.web_scrape_errors import NetworkError

        respx.route(host="104.18.27.120").mock(side_effect=httpx.ConnectError(f"connect fail for {self.SECRET_URL}"))
        transform = self._make_transform(mock_ctx)

        with patch("socket.getaddrinfo", _mock_getaddrinfo("104.18.27.120")), pytest.raises(NetworkError) as exc_info:
            transform.process(make_pipeline_row({"url": self.SECRET_URL}), mock_ctx)

        self._assert_no_url(str(exc_info.value))

    @respx.mock
    def test_body_cap_error_reason_redacts_hop_url(self, mock_ctx):
        """The streaming-cap error's message embeds the raw hop URL (http.py) —
        the transform must rebuild the message rather than persist str(e).
        This is the path the adversarial review reproduced end-to-end."""
        respx.route(host="104.18.27.120").mock(return_value=httpx.Response(200, text="x" * 64, headers={"content-type": "text/html"}))
        transform = self._make_transform(mock_ctx, max_body_bytes=16)

        with patch("socket.getaddrinfo", _mock_getaddrinfo("104.18.27.120")):
            result = transform.process(make_pipeline_row({"url": self.SECRET_URL}), mock_ctx)

        assert result.status == "error"
        assert result.reason["reason"] == "body_too_large"
        self._assert_no_url(repr(result.reason))
        assert "url" not in result.reason

    @respx.mock
    def test_non_text_content_type_reason_redacts_url_secrets(self, mock_ctx):
        respx.route(host="104.18.27.120").mock(return_value=httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"}))
        transform = self._make_transform(mock_ctx)

        with patch("socket.getaddrinfo", _mock_getaddrinfo("104.18.27.120")):
            result = transform.process(make_pipeline_row({"url": self.SECRET_URL}), mock_ctx)

        assert result.status == "error"
        assert result.reason["reason"] == "non_text_content_type"
        self._assert_no_url(repr(result.reason))
        assert "url" not in result.reason
