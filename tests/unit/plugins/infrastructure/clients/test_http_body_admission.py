"""Exercise wire refusals through dispatch, one recorded call and the public error."""

import base64
import gzip
import json
import zlib
from collections.abc import Iterator
from contextlib import closing
from unittest.mock import patch

import httpx
import pytest

from elspeth.contracts import CallStatus
from elspeth.contracts.call_data import HTTPCallError, HTTPCallResponse
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.http_policy import HTTPAuditPolicy, HTTPFailureCode
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES
from elspeth.contracts.malformed_response import HTTP_BODY_POLICY_CODES, HTTPBodyReason, MalformedResponseReason, ResponseRefusedReason
from elspeth.core.security.web import SSRFSafeRequest
from elspeth.plugins.infrastructure.clients import http as client_http
from elspeth.plugins.infrastructure.clients.http import AuditedHTTPClient, HTTPPolicyError, HTTPResponseBodyRefused
from tests.fixtures.landscape import make_recorder_with_run
from tests.fixtures.stores import MockPayloadStore

_TARGET = SSRFSafeRequest("https://example.test/data", "93.184.216.34", "example.test", 443, "/data", "https", "example.test")
_GZIP = gzip.compress(b"first", mtime=0)
_BAD_CODING = MalformedResponseReason.CONTENT_CODING_INVALID
_SIZE = ResponseRefusedReason.SIZE_LIMIT


class _OneShot(httpx.SyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._chunks = iter([data])

    def __iter__(self) -> Iterator[bytes]:
        return self._chunks


class _BrokenRead(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b"prefix"
        raise httpx.ReadError("interrupted read")


class _StalledDecoder:
    """The local decoder consumed no input and produced no output."""

    eof = False

    def __init__(self, wbits: int) -> None:
        self.unconsumed_tail = b""

    def decompress(self, data: bytes, bound: int) -> bytes:
        self.unconsumed_tail = data
        return b""


def _never_classify(_: httpx.Response) -> None:
    pytest.fail("body rejection reached the service classifier")


@pytest.mark.parametrize("path", ["direct", "pinned", "policy"])
@pytest.mark.parametrize(
    ("case", "coding", "wire", "reason", "code"),
    [
        ("unsupported", "br", b"", ResponseRefusedReason.CONTENT_CODING_NOT_SUPPORTED, "invalid_encoding"),
        ("malformed", "bad coding", b"", _BAD_CODING, "invalid_encoding"),
        ("mixed", "br, bad coding", b"", _BAD_CODING, "invalid_encoding"),
        ("invalid-gzip", "gzip", b"ab", _BAD_CODING, "invalid_encoding"),
        ("invalid-deflate", "deflate", b"\xff" * 6, _BAD_CODING, "invalid_encoding"),
        ("truncated", "gzip", _GZIP[:-1], _BAD_CODING, "invalid_encoding"),
        ("second-member", "gzip", _GZIP + _GZIP[:-2], _BAD_CODING, "invalid_encoding"),
        ("corrupt-trailer", "gzip", _GZIP[:-8] + b"\x00" * 8, _BAD_CODING, "invalid_encoding"),
        ("truncated-inner", "gzip,gzip", gzip.compress(_GZIP[:-1]), _BAD_CODING, "invalid_encoding"),
        ("invalid-length", "gzip", _GZIP, MalformedResponseReason.CONTENT_INVALID, "invalid_encoding"),
        ("exhausted", "gzip", _GZIP, ResponseRefusedReason.LENGTH_UNMEASURED, "invalid_encoding"),
        ("stalled", "gzip", _GZIP, ResponseRefusedReason.DECODER_STALLED, "invalid_encoding"),
        ("expansion", "gzip", gzip.compress(b"a" * 100), ResponseRefusedReason.DECOMPRESSION_RATIO, "response_too_large"),
        ("encoded-cap", "identity", b"x" * 65, _SIZE, "response_too_large"),
        ("decoded-cap", "gzip", gzip.compress(b"x" * 101), _SIZE, "response_too_large"),
        ("transport", "identity", b"", None, "transport_failed"),
    ],
    ids=lambda item: item if isinstance(item, str) else None,
)
def test_body_failure_records_ownership(
    path: str,
    case: str,
    coding: str,
    wire: bytes,
    reason: MalformedResponseReason | ResponseRefusedReason | None,
    code: HTTPFailureCode,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if case == "stalled":
        monkeypatch.setattr(zlib, "decompressobj", _StalledDecoder)

    def respond(request: httpx.Request) -> httpx.Response:
        headers = {"content-encoding": coding}
        if case == "invalid-length":
            headers["content-length"] = "not-digits"
        stream = _BrokenRead() if case == "transport" else _OneShot(wire)
        response = httpx.Response(200, stream=stream, headers=headers, request=request)
        if case == "exhausted":
            assert response.read() == b"first"
        return response

    transport = httpx.MockTransport(respond)
    store = MockPayloadStore()
    source = make_recorder_with_run(payload_store=store)
    policy = HTTPAuditPolicy.POWER_AUTOMATE_V1 if path == "policy" else HTTPAuditPolicy.GENERIC
    with closing(source.db):
        op = source.execution.begin_operation(source.source_node_id, "source_load", coordination_token=source.coordination_token)
        with (
            patch.object(httpx.HTTPTransport, "handle_request", new=transport.handle_request),
            patch.object(client_http, "DeadlineHTTPTransport", return_value=transport),
            closing(
                AuditedHTTPClient(
                    known_sent_values=NO_KNOWN_SENT_VALUES,
                    post_effect=CallEffect.CHANGES,
                    execution=source.execution,
                    state_id=None,
                    operation_id=op.operation_id,
                    run_id=source.run_id,
                    coordination_token=source.coordination_token,
                    telemetry_emit=lambda _event: None,
                    audit_policy=policy,
                    max_response_body_bytes=100,
                    max_encoded_response_bytes=64,
                    max_decompression_ratio=2,
                )
            ) as client,
            pytest.raises(httpx.HTTPError) as raised,
        ):
            if path == "direct":
                client.get(_TARGET.original_url, response_classifier=_never_classify)
            else:
                client.get_ssrf_safe(_TARGET, response_classifier=_never_classify)

        [call] = source.execution.get_operation_calls(op.operation_id)
        assert call.status is CallStatus.ERROR
        assert call.error_json is not None
        error = json.loads(call.error_json)
        refused: dict[str, int] = {}
        if path == "policy":
            assert isinstance(raised.value, HTTPPolicyError) and raised.value.code == code
            assert raised.value.__cause__ is None and raised.value.__context__ is None
            assert raised.value.reason is reason
            assert call.response_ref is not None
            capture = json.loads(store.retrieve(call.response_ref))["decoded_body"]
            assert capture["incomplete_reason"] == code and capture["complete"] is False
            if case == "transport":
                assert base64.b64decode(capture["body_b64"]) == b"prefix"
            if case == "decoded-cap":
                assert base64.b64decode(capture["body_b64"]) == b"x" * 100
        elif reason is not None:
            assert isinstance(raised.value, HTTPResponseBodyRefused) and raised.value.reason is reason
            assert call.response_ref is not None
            truncated = json.loads(store.retrieve(call.response_ref))["body"]
            assert truncated["_reason"] == reason.value and truncated["_captured_body"] is False
            refused = {"refused_body_size": truncated["_observed_body_size"]}
            row = raised.value.as_transform_reason()
            if reason is _SIZE:
                assert row["reason"] == "body_too_large"
                size, limit = (65, 64) if case == "encoded-cap" else (101, 100)
                assert (row["body_size"], row["max_body_bytes"]) == (size, limit)
                refused = {"refused_body_size": size, "body_limit": limit}
            else:
                assert row["reason"] == ("malformed_response" if isinstance(reason, MalformedResponseReason) else "api_error")
                assert row["error_type"] == reason.value
        else:
            assert isinstance(raised.value, httpx.ReadError)
            assert raised.value.request.method == "GET"
            assert call.response_ref is None

        if reason is None:
            assert error["type"] == ("HTTPPolicyError" if path == "policy" else "ReadError")
            assert "reason" not in error
        else:
            assert error == {
                "type": "MalformedResponseError" if isinstance(reason, MalformedResponseReason) else "ResponseRefusedError",
                "reason": reason.value,
                "message": code if path == "policy" else reason.value,
                "status_code": 200,
                **refused,
            }


@pytest.mark.parametrize("code", ["invalid_encoding", "response_too_large", "invalid_json"])
def test_policy_cannot_erase_body_reason(code: HTTPFailureCode) -> None:
    with pytest.raises(ValueError, match="classified reason"):
        HTTPPolicyError(code)
    with pytest.raises(ValueError, match="classified reason"):
        HTTPCallError(type="HTTPPolicyError", message=code)


@pytest.mark.parametrize("code", ["depth_exceeded", "unknown"])
@pytest.mark.parametrize("channel", ["exception", "audit"])
def test_policy_refuses_non_transport_diagnostics(code: str, channel: str) -> None:
    with pytest.raises(ValueError, match="closed failure code"):
        if channel == "audit":
            HTTPCallError(type="HTTPPolicyError", message=code)
        else:
            HTTPPolicyError(code)


def test_size_refusal_requires_observed_limit() -> None:
    with pytest.raises(ValueError, match="observed size"):
        HTTPResponseBodyRefused(reason=_SIZE, response_payload=HTTPCallResponse(200, {}))


def test_all_body_refusals_have_one_public_policy_code() -> None:
    expected: dict[HTTPBodyReason, HTTPFailureCode] = {
        MalformedResponseReason.CONTENT_CODING_INVALID: "invalid_encoding",
        MalformedResponseReason.CONTENT_INVALID: "invalid_encoding",
        ResponseRefusedReason.CONTENT_CODING_NOT_SUPPORTED: "invalid_encoding",
        ResponseRefusedReason.DECODER_STALLED: "invalid_encoding",
        ResponseRefusedReason.LENGTH_UNMEASURED: "invalid_encoding",
        ResponseRefusedReason.DECOMPRESSION_RATIO: "response_too_large",
        ResponseRefusedReason.SIZE_LIMIT: "response_too_large",
        ResponseRefusedReason.JSON_CANONICAL_LIMIT: "invalid_json",
    }
    assert expected == HTTP_BODY_POLICY_CODES
    for reason, code in expected.items():
        payload = HTTPCallResponse(200, {})
        refusal = (
            HTTPResponseBodyRefused(reason=reason, response_payload=payload, body_size=2, max_body_bytes=1)
            if reason is _SIZE
            else HTTPResponseBodyRefused(reason=reason, response_payload=payload)
        )
        assert client_http._policy_failure_code(refusal) == code
        assert HTTPPolicyError(code, reason=reason).reason is reason
        with pytest.raises(ValueError, match="invalid HTTP policy body classification"):
            HTTPPolicyError("transport_failed", reason=reason)
