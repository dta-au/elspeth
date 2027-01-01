"""Completeness and independent encoded and decoded budgets for audited HTTP."""

import base64
import gzip
import zlib
from collections.abc import Iterator
from contextlib import closing
from functools import partial
from unittest.mock import MagicMock

import httpx
import pytest

from elspeth.contracts import CallStatus
from elspeth.contracts.audit_protocols import CallRecorder
from elspeth.contracts.call_mode import ReplayCallEvidence
from elspeth.contracts.credential_material import REDACTED_CREDENTIAL_TEXT
from elspeth.contracts.enums import CallEffect
from elspeth.contracts.http_policy import HTTPAuditPolicy
from elspeth.contracts.known_sent_values import NO_KNOWN_SENT_VALUES, KnownSentValues
from elspeth.contracts.malformed_response import MalformedResponseReason, ResponseRefusedReason
from elspeth.plugins.infrastructure.clients.deadline import HTTPDeadline
from elspeth.plugins.infrastructure.clients.http import (
    AuditedHTTPClient,
    HTTPResponseBodyRefused,
    _response_verdict,
)
from tests.fixtures.call_dispatch import begin_recording


def _make_client(
    *,
    max_response_body_bytes: int | None = 10 * 1024 * 1024,
    audit_policy: HTTPAuditPolicy = HTTPAuditPolicy.GENERIC,
    max_encoded_response_bytes: int | None = None,
    max_decompression_ratio: int | None = None,
) -> AuditedHTTPClient:
    recorder = MagicMock(spec=CallRecorder)
    recorder.begin_call.side_effect = partial(begin_recording, recorder)
    recorder.allocate_call_index.return_value = 0
    return AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda event: None,
        timeout=5.0,
        max_response_body_bytes=max_response_body_bytes,
        max_encoded_response_bytes=max_encoded_response_bytes,
        max_decompression_ratio=max_decompression_ratio,
        audit_policy=audit_policy,
    )


def _stream_encoded(body: bytes, *, encoding: str) -> httpx.Response:
    return httpx.Response(200, stream=httpx.ByteStream(body), headers={"content-encoding": encoding, "content-type": "text/html"})


@pytest.mark.parametrize("status", [200, 401, 429, 503])
@pytest.mark.parametrize("policy", [HTTPAuditPolicy.GENERIC, HTTPAuditPolicy.POWER_AUTOMATE_V1])
def test_response_replaces_the_sensitive_header_value_before_delivery(status: int, policy: HTTPAuditPolicy) -> None:
    credential = b"unit-credential-123456"
    sent = b"Bearer " + credential
    body = b"body:" + sent + b":" + credential
    wire = gzip.compress(body)
    request = httpx.Request("GET", "https://example.test/", headers=[(b"Authorization", sent)])
    response = httpx.Response(
        status,
        stream=httpx.ByteStream(wire),
        request=request,
        headers={
            "content-encoding": "gzip",
            "content-length": str(len(wire)),
            "retry-after": "7",
            "x-echo": sent + b":" + credential,
        },
    )
    deadline = HTTPDeadline(5, lambda: 0) if policy is HTTPAuditPolicy.POWER_AUTOMATE_V1 else None
    marker = REDACTED_CREDENTIAL_TEXT.encode()
    with closing(_make_client(audit_policy=policy)) as client:
        live = client._consume_response(response, deadline=deadline, known_sent_values=KnownSentValues((credential.decode(),)))
    expected = b"body:Bearer " + marker + b":" + marker
    assert live.status_code == status and live.content == expected
    assert live.headers["x-echo"].encode() == b"Bearer " + marker + b":" + marker
    assert live.headers["retry-after"] == "7"
    assert live.headers["content-length"] == str(len(expected))
    assert credential not in repr((live.content, live.headers)).encode()
    if policy is HTTPAuditPolicy.POWER_AUTOMATE_V1:
        assert base64.b64decode(live.extensions["elspeth_decoded_body"].body_b64) == expected


@pytest.mark.parametrize(
    ("credential", "body", "expected"),
    [
        (b"k" * 15, b"k" * 15, b"k" * 15),
        (b"k" * 16, b"k" * 16, REDACTED_CREDENTIAL_TEXT.encode()),
        (b"sk-aaaa-bbbb-cccc-dddd", b"bbbb-cccc-dddd", b"bbbb-cccc-dddd"),
        (b"ordinary-key-123456", b"ordinary answer \xff", b"ordinary answer \xff"),
    ],
)
def test_response_replacement_uses_only_complete_values_of_at_least_sixteen_bytes(credential: bytes, body: bytes, expected: bytes) -> None:
    request = httpx.Request("GET", "https://example.test/?cursor=page-marker-123456", headers={"X-API-Key": credential})
    response = httpx.Response(
        200,
        content=body,
        request=request,
        headers={"content-length": str(len(body)), "content-type": "text/plain; charset=unknown"},
    )
    with closing(_make_client()) as client:
        live = client._consume_response(response, known_sent_values=KnownSentValues((credential.decode(),)))
    assert live.content == expected and live.headers["content-length"] == str(len(expected))
    assert live.request.url.params["cursor"] == "page-marker-123456"


@pytest.mark.parametrize("charset", ["hex", "idna", "unknown"])
def test_response_replacement_is_byte_based_for_unknown_charsets(charset: str) -> None:
    credential = b"byte-key-12345678"
    response = httpx.Response(
        200,
        content=credential,
        request=httpx.Request("GET", "https://example.test/", headers={"X-API-Key": credential}),
        headers={"content-type": f"text/plain; charset={charset}"},
    )
    with closing(_make_client()) as client:
        live = client._consume_response(response, known_sent_values=KnownSentValues((credential.decode(),)))
    assert live.content == REDACTED_CREDENTIAL_TEXT.encode()


@pytest.mark.parametrize(("method", "status"), [("HEAD", 200), ("GET", 103), ("GET", 204), ("GET", 205), ("GET", 304)])
@pytest.mark.parametrize(("cap", "policy"), [(None, False), (1024, False), (1024, True)])
@pytest.mark.parametrize("encoding", ["gzip", "unsupported"])
def test_no_content_stream(method: str, status: int, cap: int | None, policy: bool, encoding: str) -> None:
    url = "https://example.test/"
    headers = {"content-encoding": encoding, "content-type": "application/json;charset=unknown"}

    class Unreadable(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            pytest.fail("A no-content response reached the body reader")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, stream=Unreadable(), headers=headers)

    def classify(response: httpx.Response) -> None:
        pytest.fail("A no-content response reached a body classifier")

    audit_policy = HTTPAuditPolicy.POWER_AUTOMATE_V1 if policy else HTTPAuditPolicy.GENERIC
    with (
        closing(_make_client(max_response_body_bytes=cap, audit_policy=audit_policy)) as client,
        httpx.Client(transport=httpx.MockTransport(handler)) as transport,
    ):
        response = client._request_with_optional_body_cap(transport, method, url, headers={}, deadline=HTTPDeadline(5, lambda: 0))
        assert response.content == b""
        payload, _ = client._build_response_payload(response, url)
        assert payload.body == {"_binary": ""} and payload.body_size == 0
        assert payload.headers["content-encoding"] == encoding
        if policy:
            assert payload.decoded_body is not None and payload.decoded_body.complete
        verdict, error, crash = _response_verdict(response, classify, policy=audit_policy)
        assert verdict is CallStatus.ERROR and error is not None and crash is None
        assert error.reason is None and "reason" not in error.to_dict()


@pytest.mark.parametrize(("method", "status"), [("HEAD", 200), ("GET", 304)])
@pytest.mark.parametrize("coding", [None, "gzip"])
def test_no_content_preserves_representation_length_during_replay(method: str, status: int, coding: str | None) -> None:
    url = "https://example.test/"
    received = {"content-length": "256"}
    if coding is not None:
        received["content-encoding"] = coding
    response = httpx.Response(status, headers=received, stream=httpx.ByteStream(b""), request=httpx.Request(method, url))
    with closing(_make_client(max_response_body_bytes=2)) as client:
        live = client._consume_response(response)
        payload, _ = client._build_response_payload(live, url)
        assert payload.headers == received
        assert live.headers["content-length"] == "256"
        evidence = ReplayCallEvidence("source-call", CallStatus.ERROR, payload.to_dict(), None, 1.0)
        replay = client._restore_replay_response(evidence, method=method, expected_url=url, request_headers={})
        assert replay.content == live.content == b""
        assert replay.headers.multi_items() == live.headers.multi_items()


@pytest.mark.parametrize("filtered", ["url", "header", "coding"])
def test_decoding_never_enables_replay_of_filtered_evidence(filtered: str) -> None:
    url = f"https://{'private@' if filtered == 'url' else ''}example.test/"
    headers = [(b"content-encoding", b"gzip")]
    if filtered == "header":
        headers.append((b"set-cookie", b"session=private"))
    if filtered == "coding":
        # A no-content response can have unretained coding metadata. That
        # header disappears from the observable view but still blocks replay.
        headers = [(b"content-encoding", b"gzip\xa0")]
    status = 304 if filtered == "coding" else 200
    wire = b"" if status == 304 else gzip.compress(b"ok")
    response = httpx.Response(status, headers=headers, stream=httpx.ByteStream(wire), request=httpx.Request("GET", url))
    with closing(_make_client(max_response_body_bytes=2)) as client:
        live = client._consume_response(response)
        assert "content-encoding" not in live.headers
        payload, _ = client._build_response_payload(live, url)
        assert payload.transport is None
        assert "private" not in str(payload.to_dict())


def _raw_deflate(body: bytes) -> bytes:
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return compressor.compress(body) + compressor.flush()


def test_encoded_byte_cap_and_ratio_are_audited_failures() -> None:
    decoded = b"x" * 10_000
    compressed = gzip.compress(decoded)
    recorder = MagicMock(spec=CallRecorder)
    recorder.begin_call.side_effect = partial(begin_recording, recorder)
    recorder.allocate_call_index.return_value = 0
    for encoded_cap, ratio, expected in (
        (len(compressed) - 1, 1000, ResponseRefusedReason.SIZE_LIMIT),
        (len(compressed) + 1, 2, ResponseRefusedReason.DECOMPRESSION_RATIO),
    ):
        client = AuditedHTTPClient(
            known_sent_values=NO_KNOWN_SENT_VALUES,
            post_effect=CallEffect.CHANGES,
            execution=recorder,
            state_id="state-1",
            run_id="run-1",
            telemetry_emit=lambda event: None,
            max_response_body_bytes=20_000,
            max_encoded_response_bytes=encoded_cap,
            max_decompression_ratio=ratio,
        )
        with (
            httpx.Client(transport=httpx.MockTransport(lambda request: _stream_encoded(compressed, encoding="gzip"))) as hc,
            hc.stream("GET", "https://example.test/page") as streaming,
            pytest.raises(HTTPResponseBodyRefused) as exc,
        ):
            client._consume_response(streaming)
        assert exc.value.reason is expected
        assert exc.value.response_data["body"]["_reason"] == expected.value


def test_unsupported_content_encoding_refuses_before_body_read() -> None:
    client = _make_client()
    with (
        httpx.Client(transport=httpx.MockTransport(lambda request: _stream_encoded(b"anything", encoding="br"))) as hc,
        hc.stream("GET", "https://example.test/page") as streaming,
        pytest.raises(HTTPResponseBodyRefused) as exc,
    ):
        client._consume_response(streaming)
    assert exc.value.reason is ResponseRefusedReason.CONTENT_CODING_NOT_SUPPORTED


def test_link_header_replay_transport_requires_audit_safe_exact_value() -> None:
    client = _make_client()
    request = httpx.Request("GET", "https://example.test/search")
    safe = httpx.Response(200, content=b"ok", headers={"Link": '</search?page=2>; rel="next"'}, request=request)
    unsafe = httpx.Response(200, content=b"ok", headers={"Link": '<https://example.test/search?token=SECRET>; rel="next"'}, request=request)
    assert client._build_replay_transport(safe, logical_url="https://example.test/search") is not None
    assert client._build_replay_transport(unsafe, logical_url="https://example.test/search") is None


@pytest.mark.parametrize(
    ("request_url", "logical_url", "kept"),
    [
        ("https://192.0.2.1/p?a=1", "https://example.test/p?a=1", True),
        ("https://192.0.2.1/p?a=1", "https://example.test/p?token=value-1", False),
        ("https://192.0.2.1/p?token=value-1", "https://example.test/p?a=1", False),
    ],
)
def test_a_response_is_kept_only_if_both_addresses_have_nothing_hidden(request_url: str, logical_url: str, kept: bool) -> None:
    response = httpx.Response(200, content=b"ok", request=httpx.Request("GET", request_url))
    assert (_make_client()._build_replay_transport(response, logical_url=logical_url) is not None) is kept


@pytest.mark.parametrize(
    ("encoding", "compress"),
    [
        ("gzip", gzip.compress),
        ("deflate", zlib.compress),
        ("deflate", _raw_deflate),
    ],
)
def test_capped_response_decodes_once_not_double(encoding: str, compress) -> None:
    body = b"<html><body>" + b"hello world " * 200 + b"</body></html>"
    encoded = compress(body)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "content-encoding": encoding,
                "content-type": "text/html; charset=utf-8",
            },
            content=encoded,
        )

    client = _make_client()
    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as hc, hc.stream("GET", "https://example.test/page") as streaming:
        result = client._consume_response(streaming)

    assert result.status_code == 200
    # Content-Encoding must be stripped so .text/.content do not re-decode the
    # already-decoded body.
    assert "content-encoding" not in result.headers
    # The stale compressed length is replaced with the decoded length.
    assert result.headers["content-length"] == str(len(body))
    assert len(encoded) < len(body)
    assert result.text == body.decode()
    assert result.content == body


def test_raw_deflate_still_obeys_decoded_cap() -> None:
    encoded = _raw_deflate(b"A" * (256 * 1024))
    client = _make_client(max_response_body_bytes=4096)
    with (
        httpx.Client(transport=httpx.MockTransport(lambda request: _stream_encoded(encoded, encoding="deflate"))) as hc,
        hc.stream("GET", "https://example.test/page") as streaming,
        pytest.raises(HTTPResponseBodyRefused) as exc,
    ):
        client._consume_response(streaming)
    assert exc.value.reason is ResponseRefusedReason.SIZE_LIMIT
    assert exc.value.body_size == 4097


@pytest.mark.parametrize("policy", list(HTTPAuditPolicy))
@pytest.mark.parametrize("cap", [65536, 65537])
def test_final_deflate_byte_buffered_after_input_is_consumed(policy: HTTPAuditPolicy, cap: int) -> None:
    body = b"a" * 65537
    response = _stream_encoded(_raw_deflate(body), encoding="deflate")
    response.request = httpx.Request("GET", "https://example.test/")
    deadline = HTTPDeadline(5, lambda: 0)
    with closing(_make_client(max_response_body_bytes=cap, audit_policy=policy)) as client:
        if cap == len(body):
            assert client._consume_response(response, deadline=deadline).content == body
        else:
            with pytest.raises(HTTPResponseBodyRefused) as error:
                client._consume_response(response, deadline=deadline)
            assert error.value.reason is ResponseRefusedReason.SIZE_LIMIT
            assert error.value.body_size == 65537


def test_raw_deflate_stream_succeeds_with_encoded_and_decoded_limits() -> None:
    body = b"<html><body>raw deflate works</body></html>" * 20
    encoded = _raw_deflate(body)
    recorder = MagicMock(spec=CallRecorder)
    recorder.begin_call.side_effect = partial(begin_recording, recorder)
    recorder.allocate_call_index.return_value = 0
    client = AuditedHTTPClient(
        known_sent_values=NO_KNOWN_SENT_VALUES,
        post_effect=CallEffect.CHANGES,
        execution=recorder,
        state_id="state-1",
        run_id="run-1",
        telemetry_emit=lambda event: None,
        max_response_body_bytes=len(body),
        max_encoded_response_bytes=len(encoded),
        max_decompression_ratio=200,
    )
    with (
        httpx.Client(transport=httpx.MockTransport(lambda request: _stream_encoded(encoded, encoding="deflate"))) as hc,
        hc.stream("GET", "https://example.test/page") as streaming,
    ):
        result = client._consume_response(streaming)
    assert result.content == body


def test_capped_response_identity_success_path_preserved() -> None:
    """The header-stripping reconstruction must not corrupt the common
    uncompressed (no content-encoding) success path."""
    body = b"<html><body>plain identity body</body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=body,
        )

    client = _make_client()
    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as hc, hc.stream("GET", "https://example.test/page") as streaming:
        result = client._consume_response(streaming)

    assert result.status_code == 200
    assert result.content == body
    assert result.text == body.decode()


def test_capped_response_measures_decoded_size_not_compressed() -> None:
    """The body cap is the decompression-bomb-relevant metric: it must count the
    DECODED size, not the compressed wire size.

    Sizes are chosen so that ``len(gz) < cap < decoded_size``. A small gzip
    payload that inflates past the cap must trip ``HTTPResponseBodyRefused``
    with ``body_size`` reflecting decoded bytes. If the cap measured compressed
    bytes instead, the ~260-byte payload would slip under the 4096-byte cap and
    the error would never fire.
    """
    cap = 4096
    decoded = b"A" * (256 * 1024)  # 262144 decoded bytes
    gz = gzip.compress(decoded)
    assert len(gz) < cap < len(decoded)  # discriminator precondition

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={
                "content-encoding": "gzip",
                "content-type": "text/html; charset=utf-8",
            },
            content=gz,
        )

    client = _make_client(max_response_body_bytes=cap)
    transport = httpx.MockTransport(handler)
    with (
        httpx.Client(transport=transport) as hc,
        hc.stream("GET", "https://example.test/page") as streaming,
        pytest.raises(HTTPResponseBodyRefused) as exc_info,
    ):
        client._consume_response(streaming)

    exc = exc_info.value
    assert exc.reason is ResponseRefusedReason.SIZE_LIMIT
    assert exc.body_size == cap + 1
    # Load-bearing: body_size exceeding the ENTIRE compressed payload proves the
    # cap measured decoded, not compressed, bytes.
    assert exc.body_size > len(gz)
    assert exc.max_body_bytes == cap
    truncated = exc.response_data["body"]
    assert truncated["_truncated"] is True
    assert truncated["_reason"] == "response.size_limit"
    assert truncated["_observed_body_size"] == exc.body_size


@pytest.mark.parametrize("cap", [None, 1024])
@pytest.mark.parametrize("complete", [False, True])
def test_gzip_trailer_required(cap: int | None, complete: bool) -> None:
    encoded = gzip.compress(b"ok")

    def handler(request: httpx.Request) -> httpx.Response:
        return _stream_encoded(encoded if complete else encoded[:-8], encoding="gzip")

    with closing(_make_client(max_response_body_bytes=cap)) as client, httpx.Client(transport=httpx.MockTransport(handler)) as transport:
        if complete:
            assert client._request_with_optional_body_cap(transport, "GET", "https://example.test/", headers={}).content == b"ok"
        else:
            with pytest.raises(HTTPResponseBodyRefused, match=r"coding\.invalid"):
                client._request_with_optional_body_cap(transport, "GET", "https://example.test/", headers={})


_FIRST = gzip.compress(b"first", mtime=0)
_SECOND = gzip.compress(b"second", mtime=0)
_READ_POLICIES = [
    pytest.param(HTTPAuditPolicy.GENERIC, None, id="uncapped"),
    pytest.param(HTTPAuditPolicy.GENERIC, 11, id="capped"),
    pytest.param(HTTPAuditPolicy.POWER_AUTOMATE_V1, 11, id="power-automate"),
]


class _Chunks(httpx.SyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        yield from self.chunks


@pytest.mark.parametrize(("policy", "cap"), _READ_POLICIES)
@pytest.mark.parametrize("form", ["stream", "boundary", "eager", "eager-no-length"])
@pytest.mark.parametrize(
    ("wire", "expected"),
    [
        pytest.param(_FIRST, b"first", id="single"),
        pytest.param(_FIRST + _SECOND, b"firstsecond", id="two-members"),
        pytest.param(_FIRST[:-4], None, id="short-trailer"),
        pytest.param(_FIRST + _SECOND[:-1], None, id="short-second"),
        pytest.param(_FIRST + b"garbage", None, id="garbage"),
        pytest.param(_FIRST + _SECOND + b"garbage", None, id="garbage-after-second"),
    ],
)
def test_gzip_members_require_complete_trailers(
    policy: HTTPAuditPolicy, cap: int | None, form: str, wire: bytes, expected: bytes | None
) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        headers = {"content-encoding": "gzip"}
        if form == "boundary":
            return httpx.Response(200, headers=headers, stream=_Chunks(wire[: len(_FIRST)], wire[len(_FIRST) :]))
        if form == "stream":
            return httpx.Response(200, headers=headers, stream=httpx.ByteStream(wire))
        response = httpx.Response(200, headers=headers, content=wire)
        assert response.is_stream_consumed
        if form == "eager-no-length":
            del response.headers["content-length"]
        return response

    with (
        closing(_make_client(max_response_body_bytes=cap, audit_policy=policy)) as client,
        httpx.Client(transport=httpx.MockTransport(respond)) as transport,
    ):
        deadline = HTTPDeadline(5, lambda: 0)
        if expected is None:
            with pytest.raises(HTTPResponseBodyRefused) as error:
                client._request_with_optional_body_cap(transport, "GET", "https://example.test/", headers={}, deadline=deadline)
            assert error.value.reason is MalformedResponseReason.CONTENT_CODING_INVALID
        else:
            response = client._request_with_optional_body_cap(transport, "GET", "https://example.test/", headers={}, deadline=deadline)
            assert response.content == expected
            if policy is HTTPAuditPolicy.POWER_AUTOMATE_V1:
                capture = response.extensions["elspeth_decoded_body"]
                assert capture.complete and base64.b64decode(capture.body_b64) == expected


@pytest.mark.parametrize(("policy", "cap"), _READ_POLICIES)
@pytest.mark.parametrize(
    ("coding", "wire"),
    [
        ("gzip, gzip", gzip.compress(_FIRST + _SECOND, mtime=0)),
        ("gzip,deflate", zlib.compress(_FIRST + _SECOND)),
        ("deflate, gzip", gzip.compress(zlib.compress(b"firstsecond"), mtime=0)),
        ("  GZip, , IDENTITY, DEFLATE, ", _raw_deflate(_FIRST + _SECOND)),
    ],
)
def test_stacked_codings_decode_in_reverse_order_under_final_cap(
    policy: HTTPAuditPolicy, cap: int | None, coding: str, wire: bytes
) -> None:
    chunks = _Chunks(*(wire[i : i + 1] for i in range(len(wire))))
    response = httpx.Response(
        200, headers={"content-encoding": coding}, stream=chunks, request=httpx.Request("GET", "https://example.test/")
    )
    with closing(_make_client(max_response_body_bytes=cap, max_encoded_response_bytes=len(wire), audit_policy=policy)) as client:
        result = client._consume_response(response, deadline=HTTPDeadline(5, lambda: 0))
    assert result.content == b"firstsecond"
    assert "content-encoding" not in result.headers


@pytest.mark.parametrize("layers", [16, 17])
def test_decoder_stack_has_a_local_support_limit(layers: int) -> None:
    wire = b"ok"
    for _ in range(layers):
        wire = gzip.compress(wire, mtime=0)
    response = _stream_encoded(wire, encoding=",".join(["gzip"] * layers))
    response.request = httpx.Request("GET", "https://example.test/")
    with closing(_make_client(max_response_body_bytes=2)) as client:
        if layers == 16:
            assert client._consume_response(response).content == b"ok"
        else:
            with pytest.raises(HTTPResponseBodyRefused) as error:
                client._consume_response(response)
            assert error.value.reason is ResponseRefusedReason.CONTENT_CODING_NOT_SUPPORTED


@pytest.mark.parametrize("policy", list(HTTPAuditPolicy))
@pytest.mark.parametrize("compress", [zlib.compress, _raw_deflate])
def test_deflate_prefix_budget_is_independent_of_the_decoded_cap(policy: HTTPAuditPolicy, compress) -> None:
    wire = compress(b"ok")
    assert len(wire) > 2
    response = _stream_encoded(wire, encoding="deflate")
    response.request = httpx.Request("GET", "https://example.test/")
    with closing(_make_client(max_response_body_bytes=2, audit_policy=policy)) as client:
        result = client._consume_response(response, deadline=HTTPDeadline(5, lambda: 0))
    assert result.content == b"ok"


@pytest.mark.parametrize("policy", list(HTTPAuditPolicy))
@pytest.mark.parametrize("step", [8192, 65536])
@pytest.mark.parametrize("needs_retry", [True, False])
def test_deflate_long_prefix_limits_only_the_retry(policy: HTTPAuditPolicy, step: int, needs_retry: bool) -> None:
    encoded = zlib.compress(b"ok")
    # Empty non-final stored blocks can legally precede the first output.
    # Their length exceeds the retry buffer, irrespective of wire chunking.
    prefix = encoded[:2] + b"\x00\x00\x00\xff\xff" * 15000
    assert zlib.decompress(prefix + encoded[2:]) == b"ok"
    wire = prefix + (b"\xff" if needs_retry else encoded[2:])
    response = httpx.Response(
        200,
        headers={"content-encoding": "deflate"},
        stream=_Chunks(*(wire[i : i + step] for i in range(0, len(wire), step))),
        request=httpx.Request("GET", "https://example.test/"),
    )
    with closing(_make_client(max_response_body_bytes=2, audit_policy=policy)) as client:
        deadline = HTTPDeadline(5, lambda: 0)
        if needs_retry:
            with pytest.raises(HTTPResponseBodyRefused) as error:
                client._consume_response(response, deadline=deadline)
            assert error.value.reason is ResponseRefusedReason.SIZE_LIMIT
            assert error.value.max_body_bytes == 65536
        else:
            assert client._consume_response(response, deadline=deadline).content == b"ok"


@pytest.mark.parametrize("wire_cap", [len(_FIRST + _SECOND) - 1, len(_FIRST + _SECOND)])
@pytest.mark.parametrize("eager", [True, False])
def test_encoded_cap_applies_without_a_decoded_cap(wire_cap: int, eager: bool) -> None:
    wire = _FIRST + _SECOND
    headers = {"content-encoding": "gzip"}
    request = httpx.Request("GET", "https://example.test/")
    response = (
        httpx.Response(200, headers=headers, content=wire, request=request)
        if eager
        else httpx.Response(200, headers=headers, stream=_Chunks(_FIRST, _SECOND), request=request)
    )
    with closing(_make_client(max_response_body_bytes=None, max_encoded_response_bytes=wire_cap)) as client:
        if wire_cap == len(wire):
            assert client._consume_response(response).content == b"firstsecond"
        else:
            with pytest.raises(HTTPResponseBodyRefused) as error:
                client._consume_response(response)
            assert error.value.reason is ResponseRefusedReason.SIZE_LIMIT
            assert error.value.max_body_bytes == wire_cap
            assert error.value.body_size == len(wire)


@pytest.mark.parametrize("policy", list(HTTPAuditPolicy))
@pytest.mark.parametrize("cap", [5, 10])
def test_gzip_members_share_the_decoded_budget(policy: HTTPAuditPolicy, cap: int) -> None:
    response = httpx.Response(
        200, headers={"content-encoding": "gzip"}, stream=_Chunks(_FIRST, _SECOND), request=httpx.Request("GET", "https://example.test/")
    )
    with (
        closing(_make_client(max_response_body_bytes=cap, audit_policy=policy)) as client,
        pytest.raises(HTTPResponseBodyRefused) as error,
    ):
        client._consume_response(response, deadline=HTTPDeadline(5, lambda: 0))
    assert error.value.reason is ResponseRefusedReason.SIZE_LIMIT
    assert error.value.body_size == cap + 1
    assert error.value.max_body_bytes == cap
    if policy is HTTPAuditPolicy.POWER_AUTOMATE_V1:
        capture = error.value.response_payload.decoded_body
        assert capture is not None and not capture.complete
        assert base64.b64decode(capture.body_b64) == b"firstsecond"[:cap]
        assert capture.incomplete_reason == "response_too_large"


@pytest.mark.parametrize("cap", [None, 1024])
@pytest.mark.parametrize("encoded", [True, False])
def test_received_headers_in_audit(cap: int | None, encoded: bool) -> None:
    body = gzip.compress(b"ok") if encoded else b"ok"
    headers = {"content-encoding": "gzip", "content-length": str(len(body))} if encoded else {"transfer-encoding": "chunked"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(body))

    url = "https://example.test/"
    with closing(_make_client(max_response_body_bytes=cap)) as client, httpx.Client(transport=httpx.MockTransport(handler)) as transport:
        response = client._request_with_optional_body_cap(transport, "GET", url, headers={})
        payload, _ = client._build_response_payload(response, url)
        assert payload.headers == headers
        assert payload.body_size == 2
        if not encoded:
            assert payload.transport is not None and dict(payload.transport.headers) == headers
