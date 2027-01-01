# tests/plugins/clients/test_audited_http_client.py
"""Tests for AuditedHTTPClient."""

from collections.abc import Iterator
from functools import partial
from unittest.mock import NonCallableMagicMock, create_autospec, patch

import httpx
import pytest

from elspeth.contracts import CallStatus, CallType
from elspeth.contracts.audit_protocols import CallRecorder
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.plugins.infrastructure.clients.deadline import DeadlineBoundTransport, GuardedClient
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient
from tests.fixtures.call_dispatch import begin_recording
from tests.fixtures.factories import accept_http_response, make_streaming_response, mock_http_stream
from tests.fixtures.mock_audit import mock_audit_authority


class TestAuditedHTTPClient:
    """Tests for AuditedHTTPClient."""

    def _create_mock_execution(self) -> NonCallableMagicMock:
        """Create an autospecced CallRecorder."""
        import itertools

        mock_execution = create_autospec(CallRecorder, instance=True)
        mock_execution.begin_call.side_effect = partial(begin_recording, mock_execution)
        counter = itertools.count()
        mock_execution.allocate_call_index.side_effect = lambda _, *, member_token, work_item: next(counter)
        return mock_execution

    def test_successful_post_records_to_audit_trail(self) -> None:
        """Successful HTTP POST is recorded to audit trail with full response body."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=b'{"result": "success"}')

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                timeout=30.0,
            )

            response = client.post(
                "https://api.example.com/v1/process",
                response_classifier=accept_http_response,
                json={"data": "value"},
            )

        # Verify response
        assert response.status_code == 200

        # Verify audit record
        mock_execution.record_call.assert_called_once()
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["state_id"] == "state_123"
        assert call_kwargs["call_index"] == 0
        assert call_kwargs["call_type"] == CallType.HTTP
        assert call_kwargs["status"] == CallStatus.SUCCESS
        assert call_kwargs["request_data"].to_dict()["method"] == "POST"
        assert call_kwargs["request_data"].to_dict()["url"] == "https://api.example.com/v1/process"
        assert call_kwargs["request_data"].to_dict()["json"] == {"data": "value"}
        assert call_kwargs["response_data"].to_dict()["status_code"] == 200
        assert call_kwargs["response_data"].to_dict()["body"] == {"result": "success"}
        assert call_kwargs["latency_ms"] > 0

    def test_call_index_increments(self) -> None:
        """Each call gets a unique, incrementing call index."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response, make_streaming_response()):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            # Make multiple calls
            client.post("https://api.example.com/first", response_classifier=accept_http_response)
            client.post("https://api.example.com/second", response_classifier=accept_http_response)

        # Check call indices
        calls = mock_execution.record_call.call_args_list
        assert len(calls) == 2
        assert calls[0][1]["call_index"] == 0
        assert calls[1][1]["call_index"] == 1

    def test_failed_call_records_error(self) -> None:
        """Failed HTTP call records error details."""
        mock_execution = self._create_mock_execution()

        with mock_http_stream(httpx.ConnectError("Connection refused")):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            with pytest.raises(httpx.ConnectError):
                client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

        # Verify error was recorded
        mock_execution.record_call.assert_called_once()
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["error"].type == "ConnectError"
        assert "Connection refused" in call_kwargs["error"].message

    def test_internal_success_path_bug_crashes_without_recording_synthetic_http_error(self) -> None:
        """ELSPETH success-path bugs must not be misclassified as provider failures."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=b'{"ok": true}')

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            with (
                patch.object(client, "_filter_response_headers", side_effect=TypeError("header filter bug")),
                pytest.raises(TypeError, match="header filter bug"),
            ):
                client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

        mock_execution.record_call.assert_not_called()

    def test_auth_headers_fingerprinted_in_recorded_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Auth headers are fingerprinted (not removed) so different credentials produce different hashes.

        This is critical for audit integrity: requests with different credentials must
        have different request_hash values to distinguish them in replay/verify mode.
        The raw secret values must NOT appear in the audit trail.
        """
        # Set fingerprint key for deterministic testing, ensure dev mode is off
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-http-client")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                headers={
                    "Authorization": "Bearer secret-token",
                    "X-API-Key": "api-key-12345",
                    "Content-Type": "application/json",
                    "X-Request-Id": "req-123",
                },
            )

            client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_headers = call_kwargs["request_data"].to_dict()["headers"]

        # Auth headers should be FINGERPRINTED, not removed
        # The fingerprint format is "<fingerprint:64hexchars>"
        assert "Authorization" in recorded_headers
        assert "X-API-Key" in recorded_headers

        # Raw secrets must NOT appear
        assert "Bearer secret-token" not in recorded_headers["Authorization"]
        assert "api-key-12345" not in recorded_headers["X-API-Key"]

        # Fingerprints should be in the expected format
        assert recorded_headers["Authorization"].startswith("<fingerprint:")
        assert recorded_headers["X-API-Key"].startswith("<fingerprint:")
        # Fingerprints are 64 hex chars
        assert len(recorded_headers["Authorization"]) == len("<fingerprint:") + 64 + len(">")

        # Non-auth headers SHOULD be recorded unchanged
        assert recorded_headers["Content-Type"] == "application/json"
        assert recorded_headers["X-Request-Id"] == "req-123"

    def test_different_auth_headers_produce_different_request_hashes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Requests with different auth credentials must produce different request_hash values.

        This is the core bug fix: previously, auth headers were removed entirely,
        causing identical hashes for requests that differed only by credentials.
        With fingerprinting, each unique credential produces a unique fingerprint,
        which produces a unique request_hash.
        """
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-http-client")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        from elspeth.core.canonical import stable_hash

        mock_execution1 = self._create_mock_execution()
        mock_execution2 = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response, make_streaming_response()):
            # Client 1 with credential A
            client1 = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution1,
                state_id="state_1",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                headers={"Authorization": "Bearer credential-A"},
            )

            # Client 2 with credential B (different)
            client2 = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution2,
                state_id="state_2",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                headers={"Authorization": "Bearer credential-B"},
            )

            # Same URL and body, different credentials
            client1.post("https://api.example.com/v1/process", response_classifier=accept_http_response, json={"data": "test"})
            client2.post("https://api.example.com/v1/process", response_classifier=accept_http_response, json={"data": "test"})

        # Get the recorded request_data for each call (now CallPayload DTOs)
        request_data_1 = mock_execution1.record_call.call_args[1]["request_data"].to_dict()
        request_data_2 = mock_execution2.record_call.call_args[1]["request_data"].to_dict()

        # The request_hash values MUST be different
        hash1 = stable_hash(request_data_1)
        hash2 = stable_hash(request_data_2)

        assert hash1 != hash2, (
            "CRITICAL: Requests with different credentials produced identical hashes! This breaks replay/verify mode and audit integrity."
        )

    def test_auth_headers_removed_when_no_fingerprint_key_dev_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """In dev mode (ELSPETH_ALLOW_RAW_SECRETS=true), auth headers are removed without fingerprinting.

        This allows development without setting up fingerprint keys while still
        not leaking secrets into the audit trail.
        """
        # No fingerprint key, but dev mode enabled
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")

        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                headers={
                    "Authorization": "Bearer secret-token",
                    "Content-Type": "application/json",
                },
            )

            client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_headers = call_kwargs["request_data"].to_dict()["headers"]

        # In dev mode, auth headers are removed (no fingerprint available)
        assert "Authorization" not in recorded_headers

        # Non-auth headers still recorded
        assert recorded_headers["Content-Type"] == "application/json"

    def test_sensitive_header_without_fingerprint_key_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Sensitive headers without fingerprint key (and not dev mode) raise FrameworkBugError.

        Regression test for elspeth-780f6e39b1: previously this path silently
        dropped the header with only a logger.warning, leaving no audit trail
        for missing auth configuration.
        """
        from elspeth.contracts.errors import FrameworkBugError

        # No fingerprint key AND not dev mode
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        mock_execution = self._create_mock_execution()

        with mock_http_stream():
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                headers={
                    "Authorization": "Bearer secret-token",
                    "Content-Type": "application/json",
                },
            )

            with pytest.raises(FrameworkBugError, match="Sensitive header 'Authorization' cannot be fingerprinted"):
                client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

    def test_base_url_prepended(self) -> None:
        """Base URL is prepended to request path."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response) as requests:
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                base_url="https://api.example.com",
            )

            client.post("/v1/process", response_classifier=accept_http_response, json={"data": "value"})

        # Verify full URL was recorded
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["request_data"].to_dict()["url"] == "https://api.example.com/v1/process"

        # Verify httpx was called with full URL
        (request,) = requests
        assert request.method == "POST"
        actual_url = str(request.url)
        assert actual_url == "https://api.example.com/v1/process"

    def test_base_url_trailing_slash_url_leading_slash(self) -> None:
        """Base URL with trailing slash + URL with leading slash produces single slash."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response) as requests:
            # Both have slashes - would cause double slash with naive concat
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                base_url="https://api.example.com/",
            )

            client.post("/v1/process", response_classifier=accept_http_response)

        # Should have exactly one slash, not double
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["request_data"].to_dict()["url"] == "https://api.example.com/v1/process"

        (request,) = requests
        assert request.method == "POST"
        actual_url = str(request.url)
        assert actual_url == "https://api.example.com/v1/process"

    def test_base_url_no_trailing_slash_url_no_leading_slash(self) -> None:
        """Base URL without trailing slash + URL without leading slash produces correct URL."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response) as requests:
            # Neither has slashes - would cause missing slash with naive concat
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                base_url="https://api.example.com/v1",
            )

            client.post("process", response_classifier=accept_http_response)

        # Should have slash separator inserted
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["request_data"].to_dict()["url"] == "https://api.example.com/v1/process"

        (request,) = requests
        assert request.method == "POST"
        actual_url = str(request.url)
        assert actual_url == "https://api.example.com/v1/process"

    @pytest.mark.parametrize("capped", [False, True], ids=["uncapped", "exact-cap"])
    def test_response_body_size_recorded(self, capped: bool) -> None:
        """Read the wire body once, even without a cap, and record its byte count."""
        mock_execution = self._create_mock_execution()

        body = b'{"result": "data", "count": 42}'

        class SingleReadBody(httpx.SyncByteStream):
            consumed = False

            def __iter__(self) -> Iterator[bytes]:
                assert not self.consumed, "HTTPX buffered the body before the audited reader"
                self.consumed = True
                yield body[:5]
                yield body[5:]

        stream = SingleReadBody()
        wire = httpx.Response(200, headers={"content-length": str(len(body))}, stream=stream)
        with mock_http_stream(wire):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                max_response_body_bytes=len(body) if capped else None,
            )

            response = client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

        assert stream.consumed
        assert wire.is_closed
        assert response.content == body
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["response_data"].to_dict()["body_size"] == len(body)
        assert call_kwargs["response_data"].to_dict()["headers"]["content-length"] == str(len(body))

    def test_request_headers_merged(self) -> None:
        """Per-request headers are merged with default headers."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response) as requests:
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                headers={"Content-Type": "application/json"},
            )

            client.post(
                "https://api.example.com/v1/process",
                response_classifier=accept_http_response,
                headers={"X-Custom-Header": "custom-value"},
            )

        # Verify headers were passed to httpx
        (request,) = requests
        assert request.method == "POST"
        actual_headers = request.headers
        assert actual_headers["Content-Type"] == "application/json"
        assert actual_headers["X-Custom-Header"] == "custom-value"

    def test_timeout_passed_to_client(self) -> None:
        """Timeout configuration is passed to httpx client."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with (
            patch("elspeth.plugins.infrastructure.clients.deadline.GuardedClient", wraps=GuardedClient) as mock_client_class,
            mock_http_stream(mock_response) as requests,
        ):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                timeout=60.0,
            )

            client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

        # The timeout reaches the client, and the client's transport is the
        # deadline-bound one that makes that timeout the request's total.
        mock_client_class.assert_called_once()
        kwargs = mock_client_class.call_args.kwargs
        assert kwargs["timeout"] == 60.0
        assert kwargs["follow_redirects"] is False
        assert isinstance(kwargs["transport"], DeadlineBoundTransport)
        assert all(mount is None or isinstance(mount, DeadlineBoundTransport) for mount in kwargs["mounts"].values())
        (request,) = requests
        assert request.method == "POST"
        assert request.extensions["timeout"] == httpx.Timeout(60.0).as_dict()

    def test_response_headers_recorded(self) -> None:
        """Response headers are recorded in audit trail."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(
            headers=httpx.Headers({"content-type": "application/json", "x-request-id": "req-456"}), body=b"{}"
        )

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        response_headers = call_kwargs["response_data"].to_dict()["headers"]
        assert response_headers["content-type"] == "application/json"
        assert response_headers["x-request-id"] == "req-456"

    def test_no_base_url_uses_full_url(self) -> None:
        """When no base_url, the full URL is used as-is."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                # No base_url
            )

            client.post("https://other-api.example.com/endpoint", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["request_data"].to_dict()["url"] == "https://other-api.example.com/endpoint"

    def test_none_json_body(self) -> None:
        """HTTP call with None json body is handled."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            # Call without json
            client.post("https://api.example.com/endpoint", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["request_data"].to_dict()["json"] is None

    def test_sensitive_response_headers_filtered(self) -> None:
        """Sensitive response headers (cookies, auth) are filtered from audit trail."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(
            headers=httpx.Headers(
                {
                    "content-type": "application/json",
                    "x-request-id": "req-456",
                    "set-cookie": "session=secret-session-token; HttpOnly",
                    "www-authenticate": "Bearer realm=api",
                    "x-auth-token": "sensitive-token-value",
                }
            ),
            body=b"{}",
        )

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        response_headers = call_kwargs["response_data"].to_dict()["headers"]

        # Sensitive headers should NOT be recorded
        assert "set-cookie" not in response_headers
        assert "www-authenticate" not in response_headers
        assert "x-auth-token" not in response_headers

        # Non-sensitive headers SHOULD be recorded
        assert response_headers["content-type"] == "application/json"
        assert response_headers["x-request-id"] == "req-456"

    def test_per_request_timeout_overrides_default(self) -> None:
        """Per-request timeout overrides the client's default timeout."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response) as requests:
            # Client has default timeout of 30s
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                timeout=30.0,
            )

            # Request with per-request timeout of 120s
            client.post("https://api.example.com/endpoint", response_classifier=accept_http_response, timeout=120.0)

        # Verify per-request timeout was passed to the post() call
        (request,) = requests
        assert request.method == "POST"
        assert request.extensions["timeout"] == httpx.Timeout(120.0).as_dict()

    def test_none_timeout_uses_default(self) -> None:
        """When timeout=None is passed, the client's default timeout is used."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response) as requests:
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                timeout=45.0,  # Default
            )

            # Request without explicit timeout
            client.post("https://api.example.com/endpoint", response_classifier=accept_http_response)

        # Verify default timeout was passed to the post() call
        (request,) = requests
        assert request.method == "POST"
        assert request.extensions["timeout"] == httpx.Timeout(45.0).as_dict()

    def test_non_json_response_body_recorded_as_text(self) -> None:
        """Non-JSON response body is recorded as text."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(headers={"content-type": "text/plain"}, body=b"Plain text response")

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.post("https://api.example.com/endpoint", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["response_data"].to_dict()["body"] == "Plain text response"

    def test_json_response_body_recorded_as_dict(self) -> None:
        """JSON response body is recorded as parsed dict."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(
            headers={"content-type": "application/json; charset=utf-8"}, body=b'{"choices": [{"message": {"content": "Hello"}}]}'
        )

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.post("https://api.example.com/endpoint", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["response_data"].to_dict()["body"] == {"choices": [{"message": {"content": "Hello"}}]}

    def test_4xx_response_recorded_as_error(self) -> None:
        """HTTP 4xx responses are recorded with ERROR status."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(401, headers={"content-type": "application/json"}, body=b'{"error": "Unauthorized"}')

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response = client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

        # Response is still returned (caller decides what to do)
        assert response.status_code == 401

        # Verify ERROR status was recorded
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["response_data"].to_dict()["status_code"] == 401
        assert call_kwargs["error"].type == "HTTPError"
        assert call_kwargs["error"].status_code == 401
        assert "401" in call_kwargs["error"].message

    def test_5xx_response_recorded_as_error(self) -> None:
        """HTTP 5xx responses are recorded with ERROR status."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(503, headers={"content-type": "text/plain"}, body=b"Service Unavailable")

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response = client.post("https://api.example.com/v1/process", response_classifier=accept_http_response)

        # Response is still returned
        assert response.status_code == 503

        # Verify ERROR status was recorded
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["response_data"].to_dict()["status_code"] == 503
        assert call_kwargs["error"].type == "HTTPError"
        assert call_kwargs["error"].status_code == 503

    def test_2xx_responses_recorded_as_success(self) -> None:
        """HTTP 2xx responses (200-299) are recorded with SUCCESS status."""
        mock_execution = self._create_mock_execution()

        # Test 201 Created
        mock_response = make_streaming_response(201, body=b"{}")

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response = client.post("https://api.example.com/v1/resource", response_classifier=accept_http_response)

        assert response.status_code == 201

        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["status"] == CallStatus.SUCCESS
        assert call_kwargs["error"] is None

    def test_3xx_responses_recorded_as_success(self) -> None:
        """HTTP 3xx responses (redirects) are currently recorded as non-2xx = ERROR.

        Note: httpx follows redirects by default, so this tests the case
        when redirects are not followed.
        """
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(302, headers={"location": "https://new-location.example.com"})

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response = client.post("https://api.example.com/v1/resource", response_classifier=accept_http_response)

        assert response.status_code == 302

        # 3xx is not in 2xx range, so recorded as ERROR
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["error"].status_code == 302

    def test_large_text_response_not_truncated(self) -> None:
        """Large text responses (>100KB) are recorded completely, not truncated.

        This test verifies that the HTTP client does not truncate large non-JSON
        responses before passing them to record_call(). The payload store auto-persist
        mechanism in ExecutionRepository is designed to handle large payloads.
        """
        mock_execution = self._create_mock_execution()

        # Create 150KB text response (exceeds old 100KB truncation limit)
        large_text = "x" * 150_000

        mock_response = make_streaming_response(headers={"content-type": "text/plain"}, body=large_text.encode("utf-8"))

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.post("https://api.example.com/large-response", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_body = call_kwargs["response_data"].to_dict()["body"]

        # CRITICAL: Must record ALL 150KB, not truncated to 100KB
        assert len(recorded_body) == 150_000, f"Expected 150000 chars, got {len(recorded_body)}"
        assert recorded_body == large_text

    def test_large_json_response_not_truncated(self) -> None:
        """Large JSON responses (>100KB) are recorded as complete dict.

        This test verifies that large JSON responses are parsed and recorded
        completely without truncation.
        """
        import json

        mock_execution = self._create_mock_execution()

        # Create large JSON with >100KB when serialized
        large_json = {"items": [{"id": i, "data": "x" * 1000} for i in range(200)]}
        json_str = json.dumps(large_json)
        assert len(json_str) > 100_000, "Test setup error: JSON not large enough"

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=json_str.encode("utf-8"))

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.post("https://api.example.com/large-json", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_body = call_kwargs["response_data"].to_dict()["body"]

        # JSON should be parsed as dict, not truncated
        assert isinstance(recorded_body, dict)
        assert len(recorded_body["items"]) == 200
        assert recorded_body == large_json

    def test_binary_response_recorded_as_base64(self) -> None:
        """Binary responses (images, PDFs) are recorded as base64.

        This test verifies that binary content (which cannot be decoded as UTF-8)
        is properly handled by encoding it as base64 for JSON serialization.
        """
        import base64

        mock_execution = self._create_mock_execution()

        # Simulate a small PNG image (binary data that's not valid UTF-8)
        # PNG file signature + minimal IHDR chunk
        binary_data = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"

        mock_response = make_streaming_response(headers={"content-type": "image/png"}, body=binary_data)

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.post("https://api.example.com/image", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_body = call_kwargs["response_data"].to_dict()["body"]

        # Binary should be encoded as base64 in a dict
        assert isinstance(recorded_body, dict), f"Expected dict, got {type(recorded_body)}"
        assert "_binary" in recorded_body, "Expected '_binary' key in response body"

        # Verify we can decode it back to original binary data
        decoded = base64.b64decode(recorded_body["_binary"])
        assert decoded == binary_data, "Decoded binary data doesn't match original"

    def test_json_response_with_nan_recorded_as_parse_failure(self) -> None:
        """JSON response containing NaN is recorded as parse failure.

        This is a P1 bug fix (P1-2026-02-05): HTTP client must reject NaN/Infinity
        at the Tier 3 boundary because canonicalization cannot handle them. Recording
        as parse failure with raw text preserved ensures audit completeness without
        crashing.
        """
        mock_execution = self._create_mock_execution()

        # JSON with NaN (Python's json.loads accepts this)
        json_with_nan = '{"value": NaN, "other": "data"}'

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=json_with_nan.encode("utf-8"))

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            # Should NOT crash - should record as parse failure
            response = client.post("https://api.example.com/endpoint", response_classifier=accept_http_response)

        # Response object is still returned to caller
        assert response.status_code == 200

        # Verify audit record was created successfully (not crashed)
        mock_execution.record_call.assert_called_once()
        call_kwargs = mock_execution.record_call.call_args[1]

        # Body should be recorded as parse failure with raw text
        recorded_body = call_kwargs["response_data"].to_dict()["body"]
        assert isinstance(recorded_body, dict)
        assert recorded_body["_json_parse_failed"] is True
        assert "NaN" in recorded_body["_error"] or "non-finite" in recorded_body["_error"]
        assert recorded_body["_raw_text"] == json_with_nan

    def test_json_response_with_infinity_recorded_as_parse_failure(self) -> None:
        """JSON response containing Infinity is recorded as parse failure.

        Similar to NaN test - Infinity is also non-canonicalizable and must be
        rejected at the HTTP boundary.
        """
        mock_execution = self._create_mock_execution()

        # JSON with Infinity (Python's json.loads accepts this)
        json_with_infinity = '{"value": Infinity, "count": 42}'

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=json_with_infinity.encode("utf-8"))

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            # Should NOT crash - should record as parse failure
            response = client.post("https://api.example.com/endpoint", response_classifier=accept_http_response)

        assert response.status_code == 200
        mock_execution.record_call.assert_called_once()
        call_kwargs = mock_execution.record_call.call_args[1]

        recorded_body = call_kwargs["response_data"].to_dict()["body"]
        assert recorded_body["_json_parse_failed"] is True
        assert "Infinity" in recorded_body["_error"] or "non-finite" in recorded_body["_error"]
        assert recorded_body["_raw_text"] == json_with_infinity

    def test_json_response_with_negative_infinity_recorded_as_parse_failure(self) -> None:
        """JSON response containing -Infinity is recorded as parse failure."""
        mock_execution = self._create_mock_execution()

        json_with_neg_infinity = '{"value": -Infinity}'

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=json_with_neg_infinity.encode("utf-8"))

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response = client.post("https://api.example.com/endpoint", response_classifier=accept_http_response)

        assert response.status_code == 200
        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_body = call_kwargs["response_data"].to_dict()["body"]
        assert recorded_body["_json_parse_failed"] is True
        assert recorded_body["_raw_text"] == json_with_neg_infinity

    def test_json_response_with_nested_nan_recorded_as_parse_failure(self) -> None:
        """JSON response with NaN nested in object/array is detected and rejected.

        NaN can appear anywhere in the JSON structure - we must check recursively.
        """
        mock_execution = self._create_mock_execution()

        # NaN nested in array within object
        json_with_nested_nan = '{"data": {"values": [1, 2, NaN, 4]}}'

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=json_with_nested_nan.encode("utf-8"))

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response = client.post("https://api.example.com/endpoint", response_classifier=accept_http_response)

        assert response.status_code == 200
        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_body = call_kwargs["response_data"].to_dict()["body"]
        assert recorded_body["_json_parse_failed"] is True
        assert recorded_body["_raw_text"] == json_with_nested_nan

    def test_valid_json_response_still_works(self) -> None:
        """Ensure the NaN/Infinity fix doesn't break normal JSON parsing.

        Regression test to verify that valid JSON (including edge cases like
        null, empty objects, negative numbers) is still parsed correctly.
        """
        mock_execution = self._create_mock_execution()

        # Valid JSON with edge cases
        valid_json = '{"null_value": null, "negative": -42.5, "empty": {}, "array": [1, 2, 3]}'

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=valid_json.encode("utf-8"))

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response = client.post("https://api.example.com/endpoint", response_classifier=accept_http_response)

        assert response.status_code == 200
        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_body = call_kwargs["response_data"].to_dict()["body"]

        # Should be parsed as dict, NOT as parse failure
        assert isinstance(recorded_body, dict)
        assert "_json_parse_failed" not in recorded_body
        assert recorded_body["null_value"] is None
        assert recorded_body["negative"] == -42.5
        assert recorded_body["empty"] == {}
        assert recorded_body["array"] == [1, 2, 3]


class TestAuditedHTTPClientGet:
    """Tests for AuditedHTTPClient.get() method."""

    def _create_mock_execution(self) -> NonCallableMagicMock:
        """Create an autospecced CallRecorder."""
        import itertools

        mock_execution = create_autospec(CallRecorder, instance=True)
        mock_execution.begin_call.side_effect = partial(begin_recording, mock_execution)
        counter = itertools.count()
        mock_execution.allocate_call_index.side_effect = lambda _, *, member_token, work_item: next(counter)
        return mock_execution

    def test_successful_get_records_to_audit_trail(self) -> None:
        """Successful HTTP GET is recorded to audit trail with full response body."""
        mock_execution = self._create_mock_execution()

        # Mock httpx.Client with HTML response
        mock_response = make_streaming_response(headers={"content-type": "text/html"}, body=b"<html><body>Content</body></html>")

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                timeout=30.0,
            )

            response = client.get("https://example.com/page", response_classifier=accept_http_response)

        # Verify response
        assert response.status_code == 200
        assert response.text == "<html><body>Content</body></html>"

        # Verify audit record
        mock_execution.record_call.assert_called_once()
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["state_id"] == "state_123"
        assert call_kwargs["call_index"] == 0
        assert call_kwargs["call_type"] == CallType.HTTP
        assert call_kwargs["status"] == CallStatus.SUCCESS
        assert call_kwargs["request_data"].to_dict()["method"] == "GET"
        assert call_kwargs["request_data"].to_dict()["url"] == "https://example.com/page"
        assert call_kwargs["request_data"].to_dict()["params"] is None
        assert call_kwargs["response_data"].to_dict()["status_code"] == 200
        assert call_kwargs["response_data"].to_dict()["body"] == "<html><body>Content</body></html>"
        assert call_kwargs["latency_ms"] > 0

    def test_get_with_query_params(self) -> None:
        """GET with query params records params in audit trail and passes to httpx."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=b'{"result": "ok"}')

        with mock_http_stream(mock_response) as requests:
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response = client.get(
                "https://api.example.com/search", response_classifier=accept_http_response, params={"q": "test", "limit": 10}
            )

        # Verify response
        assert response.status_code == 200

        # Verify params were passed to httpx
        (request,) = requests
        assert request.method == "GET"
        assert str(request.url) == "https://api.example.com/search?q=test&limit=10"

        # Verify params were recorded in audit trail
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["request_data"].to_dict()["params"] == {"q": "test", "limit": 10}

    def test_get_with_base_url(self) -> None:
        """GET with base_url prepends base to path correctly."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response) as requests:
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                base_url="https://api.example.com",
            )

            client.get("/v1/resource", response_classifier=accept_http_response)

        # Verify full URL was recorded
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["request_data"].to_dict()["url"] == "https://api.example.com/v1/resource"

        # Verify httpx was called with full URL
        (request,) = requests
        assert request.method == "GET"
        actual_url = str(request.url)
        assert actual_url == "https://api.example.com/v1/resource"

    def test_get_failed_call_records_error(self) -> None:
        """Failed HTTP GET call records error details."""
        mock_execution = self._create_mock_execution()

        with mock_http_stream(httpx.ConnectError("Connection refused")):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            with pytest.raises(httpx.ConnectError):
                client.get("https://example.com/page", response_classifier=accept_http_response)

        # Verify error was recorded
        mock_execution.record_call.assert_called_once()
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["error"].type == "ConnectError"
        assert "Connection refused" in call_kwargs["error"].message

    def test_get_auth_headers_fingerprinted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """GET requests fingerprint auth headers in audit trail."""
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-http-client")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
                headers={"Authorization": "Bearer secret-token"},
            )

            client.get("https://api.example.com/resource", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_headers = call_kwargs["request_data"].to_dict()["headers"]

        # Auth header should be fingerprinted
        assert "Authorization" in recorded_headers
        assert "Bearer secret-token" not in recorded_headers["Authorization"]
        assert recorded_headers["Authorization"].startswith("<fingerprint:")

    def test_get_json_response_recorded_as_dict(self) -> None:
        """GET with JSON response records parsed dict."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=b'{"items": [1, 2, 3]}')

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.get("https://api.example.com/data", response_classifier=accept_http_response)

        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["response_data"].to_dict()["body"] == {"items": [1, 2, 3]}

    def test_get_4xx_response_recorded_as_error(self) -> None:
        """GET with 4xx response is recorded with ERROR status."""
        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response(404, headers={"content-type": "text/plain"}, body=b"Not Found")

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response = client.get("https://example.com/missing", response_classifier=accept_http_response)

        # Response is still returned
        assert response.status_code == 404

        # Verify ERROR status was recorded
        call_kwargs = mock_execution.record_call.call_args[1]
        assert call_kwargs["status"] == CallStatus.ERROR
        assert call_kwargs["response_data"].to_dict()["status_code"] == 404
        assert call_kwargs["error"].type == "HTTPError"
        assert call_kwargs["error"].status_code == 404

    def test_get_json_response_with_nan_recorded_as_parse_failure(self) -> None:
        """GET JSON response containing NaN is recorded as parse failure.

        Ensures the NaN/Infinity fix applies to GET requests as well as POST.
        """
        mock_execution = self._create_mock_execution()

        json_with_nan = '{"metric": NaN}'

        mock_response = make_streaming_response(headers={"content-type": "application/json"}, body=json_with_nan.encode("utf-8"))

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response = client.get("https://api.example.com/metrics", response_classifier=accept_http_response)

        assert response.status_code == 200
        mock_execution.record_call.assert_called_once()
        call_kwargs = mock_execution.record_call.call_args[1]

        recorded_body = call_kwargs["response_data"].to_dict()["body"]
        assert recorded_body["_json_parse_failed"] is True
        assert "NaN" in recorded_body["_error"] or "non-finite" in recorded_body["_error"]
        assert recorded_body["_raw_text"] == json_with_nan

    def test_get_with_sensitive_query_params_fingerprinted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """GET query params are fingerprinted in audit records, not on the wire."""
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-http-client")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response) as requests:
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.get(
                "https://api.example.com/search",
                response_classifier=accept_http_response,
                params={"q": "hello", "api_key": "SECRET123", "limit": 10},
            )

        (request,) = requests
        assert request.method == "GET"
        assert dict(request.url.params) == {"q": "hello", "api_key": "SECRET123", "limit": "10"}

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_params = call_kwargs["request_data"].to_dict()["params"]
        assert recorded_params["q"] == "hello"
        assert recorded_params["limit"] == 10
        assert recorded_params["api_key"] != "SECRET123"
        assert str(recorded_params["api_key"]).startswith("<fingerprint:")

    def test_get_with_sensitive_url_query_params_fingerprinted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """GET URL query params are fingerprinted in audit records, not on the wire."""
        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-http-client")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response) as requests:
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.get("https://api.example.com/search?q=hello&token=SECRET_TOKEN", response_classifier=accept_http_response)

        (request,) = requests
        assert request.method == "GET"
        assert str(request.url) == "https://api.example.com/search?q=hello&token=SECRET_TOKEN"

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_url = call_kwargs["request_data"].to_dict()["url"]
        assert "q=hello" in recorded_url
        assert "SECRET_TOKEN" not in recorded_url
        assert "token=%3Cfingerprint%3A" in recorded_url or "token=<fingerprint:" in recorded_url

    def test_get_sensitive_query_param_without_fingerprint_key_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Sensitive query params must not be recorded raw when no fingerprint key exists."""
        from elspeth.contracts.errors import FrameworkBugError

        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        mock_execution = self._create_mock_execution()

        with mock_http_stream() as requests:
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            with pytest.raises(FrameworkBugError, match="Sensitive query parameter 'token' cannot be fingerprinted"):
                client.get(
                    "https://api.example.com/search",
                    response_classifier=accept_http_response,
                    params={"q": "hello", "token": "SECRET_TOKEN"},
                )

        assert requests == []
        mock_execution.record_call.assert_not_called()

    def test_get_sensitive_query_param_dev_mode_filters_from_audit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Dev mode removes sensitive query params from audit records when no key is configured."""
        monkeypatch.delenv("ELSPETH_FINGERPRINT_KEY", raising=False)
        monkeypatch.setenv("ELSPETH_ALLOW_RAW_SECRETS", "true")

        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        with mock_http_stream(mock_response) as requests:
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.get(
                "https://api.example.com/search", response_classifier=accept_http_response, params={"q": "hello", "token": "SECRET_TOKEN"}
            )

        (request,) = requests
        assert request.method == "GET"
        assert dict(request.url.params) == {"q": "hello", "token": "SECRET_TOKEN"}

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_params = call_kwargs["request_data"].to_dict()["params"]
        assert recorded_params == {"q": "hello"}

    def test_request_ssrf_safe_fingerprints_sensitive_query_params_in_audit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SSRF-safe audit records fingerprint URL and explicit query params."""
        from elspeth.core.security.web import SSRFSafeRequest

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-http-client")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        safe_request = SSRFSafeRequest(
            original_url="https://api.example.com/search?token=URL_SECRET&q=hello",
            resolved_ip="93.184.216.34",
            host_header="api.example.com",
            port=443,
            path="/search?token=URL_SECRET&q=hello",
            scheme="https",
            bare_hostname="api.example.com",
        )

        with (
            mock_http_stream(mock_response) as requests,
            patch.object(httpx.Client, "stream", autospec=True, side_effect=httpx.Client.stream) as stream,
        ):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response, final_url, _call = client.request_ssrf_safe(
                "GET",
                safe_request,
                response_classifier=accept_http_response,
                params={"api_key": "PARAM_SECRET", "q": "hello"},
            )

        assert response.status_code == 200
        stream.assert_called_once()
        assert stream.call_args.args[1:] == ("GET", "https://93.184.216.34:443/search?token=URL_SECRET&q=hello")
        assert stream.call_args.kwargs["params"] == {"api_key": "PARAM_SECRET", "q": "hello"}
        # httpx params replace a URL's existing query on the wire. The final
        # logical URL must describe that request, including the mapped values.
        assert final_url == "https://api.example.com/search?api_key=PARAM_SECRET&q=hello"
        (request,) = requests
        assert request.method == "GET"
        assert str(request.url) == "https://93.184.216.34/search?api_key=PARAM_SECRET&q=hello"
        assert request.headers["host"] == "api.example.com"
        assert dict(request.url.params) == {"api_key": "PARAM_SECRET", "q": "hello"}

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_request = call_kwargs["request_data"].to_dict()
        assert "URL_SECRET" not in recorded_request["url"]
        assert "token=%3Cfingerprint%3A" in recorded_request["url"] or "token=<fingerprint:" in recorded_request["url"]
        assert recorded_request["params"]["q"] == "hello"
        assert recorded_request["params"]["api_key"] != "PARAM_SECRET"
        assert str(recorded_request["params"]["api_key"]).startswith("<fingerprint:")

    def test_request_ssrf_safe_telemetry_bug_does_not_double_record(self) -> None:
        """A telemetry programmer-bug after a successful SSRF record must not
        produce a second audit row (elspeth-affb35a660).

        _emit_telemetry_after_audit re-raises programmer bugs (TypeError etc.).
        request_ssrf_safe previously emitted telemetry inside the network try
        block, so that re-raise was caught by `except Exception` and triggered a
        second _record_call(ERROR) at the same call_index — a duplicate-index
        audit write that also misclassifies a telemetry bug as an HTTP failure.
        The success record+emit must sit OUTSIDE the network try (like post()/
        get()), so the bug propagates with exactly one SUCCESS record written.
        """
        from elspeth.core.security.web import SSRFSafeRequest

        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        safe_request = SSRFSafeRequest(
            original_url="https://api.example.com/page",
            resolved_ip="93.184.216.34",
            host_header="api.example.com",
            port=443,
            path="/page",
            scheme="https",
            bare_hostname="api.example.com",
        )

        def _telemetry_bug(event: object) -> None:
            raise TypeError("telemetry bug")

        with mock_http_stream(mock_response):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=_telemetry_bug,
            )
            with pytest.raises(TypeError, match="telemetry bug"):
                client.request_ssrf_safe("GET", safe_request, response_classifier=accept_http_response)

        # Exactly one audit row, and it is the SUCCESS record — not a duplicate
        # ERROR row misattributing the telemetry bug to the HTTP call.
        assert mock_execution.record_call.call_count == 1
        assert mock_execution.record_call.call_args_list[0].kwargs["status"] == CallStatus.SUCCESS

    def test_request_ssrf_safe_post_passes_query_params_to_httpx(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SSRF-safe POST must preserve explicit query params on the network request."""
        from elspeth.core.security.web import SSRFSafeRequest

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-http-client")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        mock_execution = self._create_mock_execution()

        mock_response = make_streaming_response()

        safe_request = SSRFSafeRequest(
            original_url="https://api.example.com/search",
            resolved_ip="93.184.216.34",
            host_header="api.example.com",
            port=443,
            path="/search",
            scheme="https",
            bare_hostname="api.example.com",
        )

        with mock_http_stream(mock_response) as requests:
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            client.request_ssrf_safe(
                "POST",
                safe_request,
                response_classifier=accept_http_response,
                json={"ok": True},
                params={"api_key": "PARAM_SECRET", "q": "hello"},
            )

        (request,) = requests
        assert request.method == "POST"
        assert str(request.url) == "https://93.184.216.34/search?api_key=PARAM_SECRET&q=hello"
        assert request.headers["host"] == "api.example.com"
        assert request.content == b'{"ok":true}'
        assert dict(request.url.params) == {"api_key": "PARAM_SECRET", "q": "hello"}

    def test_redirect_hop_fingerprints_sensitive_query_params_in_audit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Redirect hop audit records fingerprint sensitive query params."""
        from elspeth.core.security.web import SSRFSafeRequest

        monkeypatch.setenv("ELSPETH_FINGERPRINT_KEY", "test-key-for-http-client")
        monkeypatch.delenv("ELSPETH_ALLOW_RAW_SECRETS", raising=False)

        mock_execution = self._create_mock_execution()

        redirect_response = httpx.Response(
            302,
            headers={"location": "/next?signature=REDIRECT_SECRET&q=ok"},
            request=httpx.Request("GET", "https://api.example.com/start?api_key=FROM_SECRET"),
        )
        final_response = make_streaming_response(body=b"done")

        redirect_request = SSRFSafeRequest(
            original_url="https://api.example.com/next?signature=REDIRECT_SECRET&q=ok",
            resolved_ip="93.184.216.34",
            host_header="api.example.com",
            port=443,
            path="/next?signature=REDIRECT_SECRET&q=ok",
            scheme="https",
            bare_hostname="api.example.com",
        )

        with (
            mock_http_stream(final_response) as requests,
            patch("elspeth.plugins.infrastructure.clients.http.validate_url_for_ssrf", return_value=redirect_request),
        ):
            client = AuditedHTTPClient(
                known_sent_values=NO_KNOWN_SENT_VALUES,
                post_effect=CallEffect.CHANGES,
                **mock_audit_authority(),
                execution=mock_execution,
                state_id="state_123",
                run_id="run_abc",
                telemetry_emit=lambda event: None,
            )

            response, redirects_followed, final_url = client._follow_redirects_safe(
                redirect_response,
                max_redirects=5,
                timeout=30.0,
                original_headers={"Host": "api.example.com"},
                original_url="https://api.example.com/start?api_key=FROM_SECRET",
                known_sent_values=NO_KNOWN_SENT_VALUES,
            )

        assert response.request is final_response.request
        assert response.status_code == 200
        assert response.content == b"done"
        assert redirects_followed == 1
        assert final_url == "https://api.example.com/next?signature=REDIRECT_SECRET&q=ok"
        (request,) = requests
        assert request.method == "GET"
        assert str(request.url) == "https://93.184.216.34/next?signature=REDIRECT_SECRET&q=ok"
        assert request.headers["host"] == "api.example.com"

        call_kwargs = mock_execution.record_call.call_args[1]
        recorded_request = call_kwargs["request_data"].to_dict()
        assert recorded_request["hop_number"] == 1
        assert "REDIRECT_SECRET" not in recorded_request["url"]
        assert "signature=%3Cfingerprint%3A" in recorded_request["url"] or "signature=<fingerprint:" in recorded_request["url"]
        assert "FROM_SECRET" not in recorded_request["redirect_from"]
        assert (
            "api_key=%3Cfingerprint%3A" in recorded_request["redirect_from"] or "api_key=<fingerprint:" in recorded_request["redirect_from"]
        )
