"""Tests for blob_fetch transform."""

from __future__ import annotations

import hashlib
import socket
import urllib.parse
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.audit import Call
from elspeth.contracts.call_mode import ReplaySSRFRequest
from elspeth.contracts.enums import CallEffect, RunMode
from elspeth.contracts.schema_contract import PipelineRow, SchemaContract
from elspeth.contracts.uri import HttpTarget
from elspeth.core.security.web import SSRFBlockedError, SSRFSafeRequest
from elspeth.testing import make_field, make_pipeline_row
from tests.fixtures.factories import make_context

DYNAMIC_SCHEMA = {"mode": "observed", "guaranteed_fields": ["url"]}


class _PayloadStoreFake:
    def __init__(self) -> None:
        self.stored_payloads: list[bytes] = []

    def store(self, content: bytes) -> str:
        self.stored_payloads.append(content)
        return hashlib.sha256(content).hexdigest()


def _safe_request_for(url: str | HttpTarget, *, resolved_ip: str = "203.0.113.10") -> SSRFSafeRequest:
    if isinstance(url, HttpTarget):
        url = url.url
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    hostname = parsed.hostname
    assert hostname is not None
    default_port = 443 if scheme == "https" else 80
    host_header = parsed.netloc if port != default_port else hostname
    return SSRFSafeRequest(
        original_url=url,
        resolved_ip=resolved_ip,
        host_header=host_header,
        port=port,
        path=path,
        scheme=scheme,
        bare_hostname=hostname,
    )


def _call() -> Call:
    return Call(
        effect_class=CallEffect.READS,
        settled_at=datetime.now(UTC),
        call_id="test-call-id",
        call_index=0,
        call_type=CallType.HTTP,
        status=CallStatus.SUCCESS,
        request_hash="test-request-hash",
        created_at=datetime.now(UTC),
        state_id="state-123",
        request_ref="test-request-ref-hash",
        response_hash="test-response-hash",
        response_ref="test-response-ref-hash",
        latency_ms=100.0,
    )


def _config(**overrides: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "schema": DYNAMIC_SCHEMA,
        "url_field": "url",
        "http": {
            "abuse_contact": "ops@example.com",
            "fetch_reason": "unit test",
        },
    }
    config.update(overrides)
    return config


def test_blob_fetch_does_not_read_an_original_header_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.transforms.blob_fetch as blob_fetch_module
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    def _url_validation_forbidden(*_args: Any, **_kwargs: Any) -> SSRFSafeRequest:
        raise AssertionError("header alias must not reach URL validation")

    monkeypatch.setattr(blob_fetch_module, "validate_url_for_ssrf", _url_validation_forbidden)
    transform = BlobFetch(_config(url_field="Original URL"))
    contract = SchemaContract(
        mode="OBSERVED",
        fields=(make_field("url", str, original_name="Original URL"),),
        locked=True,
    )

    result = transform.process(PipelineRow({"url": "https://example.test/data.csv"}, contract), make_context())

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["error_type"] == "KeyError"
    assert result.retryable is False


def test_blob_fetch_fixed_url_needs_no_url_column(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.transforms.blob_fetch as blob_fetch_module
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    fixed_url = "https://example.test/data.csv"
    seen: list[str] = []

    def _validate(target: HttpTarget, *, allowed_ranges: Any = ()) -> SSRFSafeRequest:
        del allowed_ranges
        seen.append(target.url)
        return _safe_request_for(target)

    monkeypatch.setattr(blob_fetch_module, "validate_url_for_ssrf", _validate)
    options = _config(url=fixed_url, schema={"mode": "observed"})
    options.pop("url_field")
    transform = BlobFetch(options)
    transform._payload_store = _PayloadStoreFake()
    response = httpx.Response(
        200,
        content=b"id,name\n1,alice\n",
        headers={"content-type": "text/csv"},
        request=httpx.Request("GET", "https://203.0.113.10:443/data.csv"),
    )
    monkeypatch.setattr(transform, "_fetch_url", lambda _safe, _ctx, *, parse: (response, fixed_url, _call()))

    result = transform.process(make_pipeline_row({"batch_id": "run-1"}), make_context())

    assert transform.declared_input_fields == frozenset()
    assert seen == [fixed_url]
    assert result.status == "success"
    assert result.row is not None
    assert result.row["batch_id"] == "run-1"
    assert result.row["fetch_url_final"] == fixed_url


def test_blob_fetch_fixed_url_invariant_probe_is_offline_and_restores_configured_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    options = _config(url="https://example.invalid/data.csv", schema={"mode": "observed"})
    options.pop("url_field")
    transform = BlobFetch(options)
    rows = transform.forward_invariant_probe_rows(make_pipeline_row({"batch_id": "run-1"}))

    def _probe_ip_only(host: str, *_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        assert host == "93.184.216.34", "probe must not resolve the configured hostname"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, 0))]

    monkeypatch.setattr("socket.getaddrinfo", _probe_ip_only)
    result = transform.execute_forward_invariant_probe(rows, make_context())

    assert result.status == "success"
    assert transform._url == "https://example.invalid/data.csv"


@pytest.mark.parametrize(
    ("url", "include_url_field"),
    [(None, False), ("https://example.test/data.csv", True)],
)
def test_blob_fetch_requires_exactly_one_url_source(url: str | None, include_url_field: bool) -> None:
    from elspeth.plugins.infrastructure.config_base import PluginConfigError
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    options = _config()
    if not include_url_field:
        options.pop("url_field")
    if url is not None:
        options["url"] = url

    with pytest.raises(PluginConfigError, match=r"url.*url_field"):
        BlobFetch(options)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://127.0.0.1/private", "https://example.test:0/"])
def test_blob_fetch_rejects_unsafe_fixed_url_before_dns(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from elspeth.plugins.infrastructure.config_base import PluginConfigError
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    def _dns_forbidden(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("configuration must not resolve DNS")

    monkeypatch.setattr("socket.getaddrinfo", _dns_forbidden)
    options = _config(url=url, schema={"mode": "observed"})
    options.pop("url_field")

    with pytest.raises(PluginConfigError, match="url"):
        BlobFetch(options)


def test_blob_fetch_stores_body_and_emits_blob_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.transforms.blob_fetch as blob_fetch_module
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    monkeypatch.setattr(
        blob_fetch_module,
        "validate_url_for_ssrf",
        lambda url, allowed_ranges=(): _safe_request_for(url),
    )

    body = b"id,name\n1,alice\n"
    response = httpx.Response(
        200,
        content=body,
        headers={"content-type": "text/csv; charset=utf-8"},
        request=httpx.Request("GET", "https://203.0.113.10:443/data.csv"),
    )
    transform = BlobFetch(_config())
    payload_store = _PayloadStoreFake()
    transform._payload_store = payload_store
    monkeypatch.setattr(transform, "_fetch_url", lambda _safe, _ctx, *, parse: (response, "https://example.test/data.csv", _call()))

    result = transform.process(
        make_pipeline_row({"url": "https://example.test/data.csv", "batch_id": "run-1"}),
        make_context(),
    )

    assert result.status == "success"
    assert result.row is not None
    output = result.row.to_dict()
    expected_hash = hashlib.sha256(body).hexdigest()
    assert payload_store.stored_payloads == [body]
    assert output["url"] == "https://example.test/data.csv"
    assert output["batch_id"] == "run-1"
    assert output["blob_ref"] == expected_hash
    assert output["blob_sha256"] == expected_hash
    assert output["blob_content_type"] == "text/csv"
    assert output["blob_size_bytes"] == len(body)
    assert output["fetch_status"] == 200
    assert output["fetch_url_final"] == "https://example.test/data.csv"
    assert output["fetch_url_final_ip"] == "203.0.113.10"


def test_blob_fetch_redacts_persisted_final_url(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.transforms.blob_fetch as blob_fetch_module
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "blob-fetch-test-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    original_url = "https://example.test/data.csv?token=ORIGINAL_SECRET"
    final_url = "https://alice:password@redirect.test/data.csv?sig=FINAL_SECRET&view=full#fragment-secret"
    monkeypatch.setattr(
        blob_fetch_module,
        "validate_url_for_ssrf",
        lambda url, allowed_ranges=(): _safe_request_for(url),
    )

    response = httpx.Response(
        200,
        content=b"id,name\n1,alice\n",
        headers={"content-type": "text/csv"},
        request=httpx.Request("GET", "https://203.0.113.10:443/data.csv"),
    )
    transform = BlobFetch(_config())
    transform._payload_store = _PayloadStoreFake()
    monkeypatch.setattr(transform, "_fetch_url", lambda _safe, _ctx, *, parse: (response, final_url, _call()))

    result = transform.process(make_pipeline_row({"url": original_url}), make_context())

    assert result.status == "success"
    assert result.row is not None
    persisted_url = result.row.to_dict()["fetch_url_final"]
    parsed = urllib.parse.urlsplit(persisted_url)
    assert parsed.username is None
    assert parsed.password is None
    assert parsed.netloc == "redirect.test"
    assert parsed.fragment == ""
    assert urllib.parse.parse_qs(parsed.query)["view"] == ["full"]
    assert urllib.parse.parse_qs(parsed.query)["sig"][0].startswith("<fingerprint:")
    assert "password" not in persisted_url
    assert "FINAL_SECRET" not in persisted_url
    assert "fragment-secret" not in persisted_url


def test_blob_fetch_redacts_url_in_error_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.transforms.blob_fetch as blob_fetch_module
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "blob-fetch-test-key")
    monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)
    original_url = "https://alice:password@example.test/file.pdf?token=ERROR_SECRET#fragment-secret"
    monkeypatch.setattr(
        blob_fetch_module,
        "validate_url_for_ssrf",
        lambda url, allowed_ranges=(): _safe_request_for(url),
    )

    response = httpx.Response(
        200,
        content=b"%PDF-1.7",
        headers={"content-type": "application/pdf"},
        request=httpx.Request("GET", "https://203.0.113.10:443/file.pdf"),
    )
    transform = BlobFetch(_config())
    transform._payload_store = _PayloadStoreFake()
    monkeypatch.setattr(transform, "_fetch_url", lambda _safe, _ctx, *, parse: (response, original_url, _call()))

    result = transform.process(make_pipeline_row({"url": original_url}), make_context())

    assert result.status == "error"
    assert result.reason is not None
    persisted_reason = repr(result.reason)
    assert "password" not in persisted_reason
    assert "ERROR_SECRET" not in persisted_reason
    assert "fragment-secret" not in persisted_reason
    # The URL is row data: no part of it is persisted in the reason (C3).
    assert "url" not in result.reason
    assert "example.test" not in persisted_reason


def test_blob_fetch_blocks_ssrf_rejected_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.transforms.blob_fetch as blob_fetch_module
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    def _blocked(url: str, allowed_ranges=()) -> SSRFSafeRequest:
        raise SSRFBlockedError(f"blocked: {url}", kind="blocked_range")

    monkeypatch.setattr(blob_fetch_module, "validate_url_for_ssrf", _blocked)

    result = BlobFetch(_config()).process(
        make_pipeline_row({"url": "http://127.0.0.1/data.csv"}),
        make_context(),
    )

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["reason"] == "validation_failed"
    assert result.reason["error_type"] == "SSRFBlockedError"


def test_blob_fetch_replay_uses_archived_pin_without_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.transforms.blob_fetch as blob_fetch_module
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    url = "https://example.test/file.pdf"
    captured: list[SSRFSafeRequest] = []

    class _ReplaySession:
        mode = RunMode.REPLAY

        def replay_ssrf_request(self, **_kwargs: Any) -> ReplaySSRFRequest:
            safe = _safe_request_for(url, resolved_ip="93.184.216.34")
            return ReplaySSRFRequest(
                safe.original_url,
                safe.resolved_ip,
                safe.host_header,
                safe.port,
                safe.path,
                safe.scheme,
                safe.bare_hostname,
            )

    def _dns_forbidden(*_args: Any, **_kwargs: Any) -> SSRFSafeRequest:
        raise AssertionError("DNS validation called during replay")

    monkeypatch.setattr(blob_fetch_module, "validate_url_for_ssrf", _dns_forbidden)
    transform = BlobFetch(_config())
    response = httpx.Response(
        200,
        content=b"%PDF-1.7",
        headers={"content-type": "application/pdf"},
        request=httpx.Request("GET", "https://93.184.216.34/file.pdf"),
    )

    def _fetch(safe: SSRFSafeRequest, _ctx: Any, *, parse: object) -> tuple[httpx.Response, str, Call]:
        captured.append(safe)
        return response, url, _call()

    monkeypatch.setattr(transform, "_fetch_url", _fetch)
    ctx = make_context()
    ctx.call_mode_session = _ReplaySession()
    ctx.run_mode = RunMode.REPLAY
    ctx.replay_from = "source-run"
    result = transform.process(make_pipeline_row({"url": url}), ctx)

    assert result.status == "error"
    assert captured[0].resolved_ip == "93.184.216.34"


def test_blob_fetch_rejects_unapproved_content_type(monkeypatch: pytest.MonkeyPatch) -> None:
    import elspeth.plugins.transforms.blob_fetch as blob_fetch_module
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    monkeypatch.setattr(
        blob_fetch_module,
        "validate_url_for_ssrf",
        lambda url, allowed_ranges=(): _safe_request_for(url),
    )

    response = httpx.Response(
        200,
        content=b"%PDF-1.7",
        headers={"content-type": "application/pdf"},
        request=httpx.Request("GET", "https://203.0.113.10:443/file.pdf"),
    )
    transform = BlobFetch(_config())
    payload_store = _PayloadStoreFake()
    transform._payload_store = payload_store
    monkeypatch.setattr(transform, "_fetch_url", lambda _safe, _ctx, *, parse: (response, "https://example.test/file.pdf", _call()))

    result = transform.process(make_pipeline_row({"url": "https://example.test/file.pdf"}), make_context())

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["reason"] == "unsupported_content_type"
    assert result.reason["content_type"] == "application/pdf"
    assert payload_store.stored_payloads == []


def test_blob_fetch_rejection_metadata_keeps_the_raw_header_not_the_normalized_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The allow-list decision uses the normalized media type, but the routed
    error metadata reports the header exactly as the server sent it — the two
    halves of the parsed _ContentType must not collapse into one value."""
    import elspeth.plugins.transforms.blob_fetch as blob_fetch_module
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    monkeypatch.setattr(
        blob_fetch_module,
        "validate_url_for_ssrf",
        lambda url, allowed_ranges=(): _safe_request_for(url),
    )

    response = httpx.Response(
        200,
        content=b"%PDF-1.7",
        headers={"content-type": "Application/PDF; charset=binary"},
        request=httpx.Request("GET", "https://203.0.113.10:443/file.pdf"),
    )
    transform = BlobFetch(_config())
    payload_store = _PayloadStoreFake()
    transform._payload_store = payload_store
    monkeypatch.setattr(transform, "_fetch_url", lambda _safe, _ctx, *, parse: (response, "https://example.test/file.pdf", _call()))

    result = transform.process(make_pipeline_row({"url": "https://example.test/file.pdf"}), make_context())

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["reason"] == "unsupported_content_type"
    assert result.reason["content_type"] == "Application/PDF; charset=binary"
    assert payload_store.stored_payloads == []


def test_blob_fetch_records_absent_content_type_header_as_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """An absent Tier-3 content-type header is recorded as None in the routed
    error metadata — never fabricated as an externally-supplied empty string."""
    import elspeth.plugins.transforms.blob_fetch as blob_fetch_module
    from elspeth.plugins.transforms.blob_fetch import BlobFetch

    monkeypatch.setattr(
        blob_fetch_module,
        "validate_url_for_ssrf",
        lambda url, allowed_ranges=(): _safe_request_for(url),
    )

    response = httpx.Response(
        200,
        content=b"payload",
        request=httpx.Request("GET", "https://203.0.113.10:443/file"),
    )
    assert "content-type" not in response.headers
    transform = BlobFetch(_config())
    payload_store = _PayloadStoreFake()
    transform._payload_store = payload_store
    monkeypatch.setattr(transform, "_fetch_url", lambda _safe, _ctx, *, parse: (response, "https://example.test/file", _call()))

    result = transform.process(make_pipeline_row({"url": "https://example.test/file"}), make_context())

    assert result.status == "error"
    assert result.reason is not None
    assert result.reason["reason"] == "unsupported_content_type"
    assert result.reason["content_type"] is None
    assert "None" in result.reason["error"]
    assert payload_store.stored_payloads == []


def test_discovery_registers_blob_fetch() -> None:
    from elspeth.plugins.infrastructure.manager import PluginManager

    manager = PluginManager()
    manager.register_builtin_plugins()

    transform = manager.get_transform_by_name("blob_fetch")
    assert transform.name == "blob_fetch"


@pytest.mark.parametrize("status", [100, 200, 204, 205, 304, 600])
def test_blob_status_and_empty_payload_agree_with_recorded_call(status: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import closing
    from unittest.mock import patch

    import respx

    from elspeth.plugins.transforms.blob_fetch import BlobFetch
    from tests.unit.plugins.clients.test_http import recorded_row
    from tests.unit.plugins.transforms.test_web_scrape import _mock_getaddrinfo, _RateLimitRegistryFake

    with (
        recorded_row() as (ctx, factory),
        patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")),
        respx.mock,
        closing(BlobFetch(_config(allowed_content_types=["text/csv"]))) as transform,
    ):
        store = _PayloadStoreFake()
        monkeypatch.setattr(ctx, "payload_store", store)
        monkeypatch.setattr(ctx, "rate_limit_registry", _RateLimitRegistryFake())
        respx.get("https://93.184.216.34:443/file").respond(status, content=b"", headers={"content-type": "text/csv"})
        transform.on_start(ctx)
        result = transform.process(make_pipeline_row({"url": "https://example.test/file"}), ctx)
        [call] = factory.execution.get_all_calls_for_run(ctx.run_id)
        if status == 200:
            assert call.status is CallStatus.SUCCESS and result.status == "success"
            assert store.stored_payloads == [b""]
        else:
            assert call.status is CallStatus.ERROR
            assert result.status == "error" and result.reason is not None
            assert result.reason["reason"] == "api_error" and not result.retryable
            assert store.stored_payloads == []


@pytest.mark.parametrize(
    "media",
    ["application/pdf", "text/csv", None, "broken", "text/csv; charset", 'text/csv; name="data.csv"'],
    ids=["refused", "admitted", "missing", "invalid", "missing-value", "parameter"],
)
def test_fetch_audits_media_before_storage(media: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from unittest.mock import patch

    import respx

    from elspeth.plugins.transforms.blob_fetch import BlobFetch
    from tests.unit.plugins.clients.test_http import recorded_row
    from tests.unit.plugins.transforms.test_web_scrape import _mock_getaddrinfo, _RateLimitRegistryFake

    body = b"id\n1\n"
    with recorded_row() as (ctx, factory), patch("socket.getaddrinfo", _mock_getaddrinfo("93.184.216.34")), respx.mock:
        store = _PayloadStoreFake()
        monkeypatch.setattr(ctx, "payload_store", store)
        monkeypatch.setattr(ctx, "rate_limit_registry", _RateLimitRegistryFake())
        transform = BlobFetch(_config(allowed_content_types=["text/csv"]))
        respx.get("https://93.184.216.34:443/file").respond(200, content=body, headers={"content-type": media} if media is not None else {})
        transform.on_start(ctx)
        try:
            result = transform.process(make_pipeline_row({"url": "https://example.test/file"}), ctx)
        finally:
            transform.close()
        [call] = factory.execution.get_all_calls_for_run(ctx.run_id)
        if media in ("text/csv", 'text/csv; name="data.csv"'):
            assert call.status is CallStatus.SUCCESS
            assert result.row is not None and result.row["blob_content_type"] == "text/csv"
            assert store.stored_payloads == [body]
        else:
            assert result.status == "error" and result.row is None and store.stored_payloads == []
            assert call.status is CallStatus.ERROR and call.error_json is not None
            error = json.loads(call.error_json)
            assert result.reason is not None
            if media in ("broken", "text/csv; charset"):
                assert (error["type"], error["reason"]) == ("MalformedResponseError", "media_type.invalid")
                assert "content_type" not in result.reason
            else:
                assert (error["type"], error["reason"]) == ("ResponseRefusedError", "content_type_not_allowed")
                assert result.reason["content_type"] == media
