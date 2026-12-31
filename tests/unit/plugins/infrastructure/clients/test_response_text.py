"""Admission of HTTP text and JSON from the received field and wire bytes."""

import sys
from decimal import Decimal

import httpx
import pytest

from elspeth.contracts.malformed_response import (
    MalformedResponseError,
    MalformedResponseReason,
    ResponseRefusedError,
    ResponseRefusedReason,
)
from elspeth.plugins.infrastructure.clients.response_text import (
    ResponseAdmissionError,
    decode_response_text,
    parse_response_json,
    response_media_type,
)


def _response(content_type: bytes, body: bytes = b"ok") -> httpx.Response:
    return httpx.Response(200, headers=[(b"Content-Type", content_type)], content=body)


@pytest.mark.parametrize(
    "field",
    [
        b"text/html;charset=utf-8;",
        b" text/html \t; ;\t; charset=UTF-8;\t;",
        b'application/json; x="a;b\\"\\\\\xff"; charset="UTF-8";',
        b'application/json; x="\xc3\xa9";',
    ],
)
def test_empty_parameter_slots_and_opaque_quoted_values(field: bytes) -> None:
    assert decode_response_text(_response(field, b'"caf\xc3\xa9"'), media="json") == '"café"'


@pytest.mark.parametrize(
    "field",
    [
        b"",
        b"plain",
        b"text/\xff",
        b"text/html; x=\xff",
        b'text/html; x="\r"',
        b'text/html; x="\\\x7f"',
        b'text/html; x="unclosed',
        b"text/html; charset",
        b"text/html; charset =utf-8",
        b"text/html; charset=",
        b"text/html; charset=utf-8 trailing",
    ],
)
def test_bad_media_grammar(field: bytes) -> None:
    with pytest.raises(MalformedResponseError) as caught:
        decode_response_text(_response(field), media="text")
    assert caught.value.reason is MalformedResponseReason.MEDIA_TYPE_INVALID


def test_media_type_uses_wire_spelling_for_quoted_values() -> None:
    response = _response(b' TeXT/HTML; X="\xc3\xa9";; ChArSeT="utf-8"')
    admitted = response_media_type(response)
    assert admitted is not None
    assert admitted.essence == "text/html"
    assert admitted.params == (("x", "\xc3\xa9"), ("charset", "utf-8"))


def test_multiple_content_type_fields_are_not_a_single_declaration() -> None:
    response = httpx.Response(200, content=b"ok", headers=[("Content-Type", "text/html"), ("content-type", "text/html")])
    with pytest.raises(MalformedResponseError) as caught:
        decode_response_text(response, media="text")
    assert caught.value.reason is MalformedResponseReason.MEDIA_TYPE_INVALID


@pytest.mark.parametrize(
    "label",
    [
        b'""',
        b'"utf 8"',
        b'"utf-\xff"',
        b"x" * 41,
        b"shift" + b"-" * 40 + b"jis",
        b"utf-8; Charset=utf-8",
        b"utf-8; charset=ascii",
        b"utf-8!",
    ],
)
def test_invalid_declaration_cannot_become_a_codec_alias(label: bytes) -> None:
    with pytest.raises(MalformedResponseError) as caught:
        decode_response_text(_response(b"text/plain; charset=" + label), media="text")
    assert caught.value.reason is MalformedResponseReason.CHARSET_LABEL_INVALID


@pytest.mark.parametrize("label", [b"shift_jis", b"iso-8859-99", b"unknown!", b"x" * 40])
def test_unsupported_labels_are_our_policy(label: bytes) -> None:
    with pytest.raises(ResponseRefusedError) as caught:
        decode_response_text(_response(b"text/plain; charset=" + label), media="text")
    assert caught.value.reason is ResponseRefusedReason.CHARSET_NOT_ALLOWED


@pytest.mark.parametrize(
    ("charset", "body", "text"),
    [
        (b"UTF-16", b"AB", "\u4142"),
        (b"UTF-16", b"\xff\xfeA\x00", "A"),
        (b"UTF-16", b"\xfe\xff\x00A", "A"),
        (b"UTF-16LE", b"AB", "\u4241"),
        (b"UTF-16BE", b"AB", "\u4142"),
        (b"UTF-8", b"caf\xc3\xa9", "café"),
        (b"US-ASCII", b"ok", "ok"),
        (b"windows-1252", b"\x80", "€"),
        (b"ISO-8859-1", b"caf\xe9", "café"),
    ],
)
def test_declarations_decode_independently_of_platform(charset: bytes, body: bytes, text: str) -> None:
    assert decode_response_text(_response(b"text/plain; charset=" + charset, body), media="text") == text


@pytest.mark.parametrize("label", [b"utf-8", b"ascii", b"utf-16"])
def test_strict_declared_encoding_failure_is_malformed(label: bytes) -> None:
    with pytest.raises(MalformedResponseError) as caught:
        decode_response_text(_response(b"text/plain; charset=" + label, b"\xff"), media="text")
    assert caught.value.reason is MalformedResponseReason.CONTENT_INVALID


def test_local_default_decode_failure_is_our_limit() -> None:
    with pytest.raises(ResponseRefusedError) as caught:
        decode_response_text(_response(b"text/plain", b"\xff"), media="text")
    assert caught.value.reason is ResponseRefusedReason.DEFAULT_CHARSET


@pytest.mark.parametrize("suffix", [b"", b"; charset=iso-8859-1", b"; charset=unknown"])
def test_json_bytes_must_be_utf8_even_with_a_conflicting_label(suffix: bytes) -> None:
    with pytest.raises(MalformedResponseError) as caught:
        decode_response_text(_response(b"application/json" + suffix, b'"\xe9"'), media="json")
    assert caught.value.reason is MalformedResponseReason.CONTENT_INVALID


@pytest.mark.parametrize("essence", [b"application/json", b"application/problem+json"])
def test_declared_json_representation_requires_utf8_in_text_consumers(essence: bytes) -> None:
    with pytest.raises(MalformedResponseError) as caught:
        decode_response_text(_response(essence + b"; charset=iso-8859-1", b'"\xe9"'), media="text")
    assert caught.value.reason is MalformedResponseReason.CONTENT_INVALID


def test_absent_media_type_keeps_the_consumers_encoding_rule() -> None:
    response = httpx.Response(200, content=b'"\xe9"')
    assert response_media_type(response) is None
    with pytest.raises(ResponseRefusedError) as text_error:
        decode_response_text(response, media="text")
    assert text_error.value.reason is ResponseRefusedReason.DEFAULT_CHARSET
    with pytest.raises(MalformedResponseError) as json_error:
        decode_response_text(response, media="json")
    assert json_error.value.reason is MalformedResponseReason.CONTENT_INVALID


def test_superfluous_json_label_and_utf8_only_text_are_our_limits() -> None:
    with pytest.raises(ResponseRefusedError) as json_error:
        decode_response_text(_response(b"application/json; charset=iso-8859-1", b"{}"), media="json")
    assert json_error.value.reason is ResponseRefusedReason.CHARSET_NOT_ALLOWED
    with pytest.raises(ResponseRefusedError) as text_error:
        decode_response_text(_response(b"text/plain; charset=iso-8859-1", b"\xe9"), media="utf8_only")
    assert text_error.value.reason is ResponseRefusedReason.CHARSET_NOT_ALLOWED


@pytest.mark.parametrize(("method", "status"), [("HEAD", 200), ("GET", 103), ("GET", 204), ("GET", 205), ("GET", 304)])
def test_no_content_precedes_any_media_or_decode_decision(method: str, status: int) -> None:
    response = httpx.Response(status, request=httpx.Request(method, "https://example.org"), headers={"Content-Type": "bad"})
    with pytest.raises(ResponseAdmissionError, match=r"^unaccepted_status$"):
        decode_response_text(response, media="json")


@pytest.mark.parametrize("text", ["{", "NaN", '{"x":Infinity}', "-Infinity", "{} trailing"])
def test_json_syntax_errors_are_malformed(text: str) -> None:
    with pytest.raises(MalformedResponseError) as caught:
        parse_response_json(text, check_depth=True)
    assert caught.value.reason is MalformedResponseReason.INVALID_JSON


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('{"value":[],"value":[]}', id="duplicate"),
        pytest.param("1" * (sys.get_int_max_str_digits() + 1), id="digits"),
        pytest.param("[" * (sys.getrecursionlimit() + 1) + "]" * (sys.getrecursionlimit() + 1), id="depth"),
    ],
)
def test_json_parser_limits_are_our_policy(text: str) -> None:
    with pytest.raises(ResponseRefusedError) as caught:
        parse_response_json(text, check_depth=True)
    assert caught.value.reason is ResponseRefusedReason.JSON_LIMIT


def test_json_depth_check_ignores_brackets_in_strings() -> None:
    value = "[" * (sys.getrecursionlimit() + 1)
    assert parse_response_json('{"value":"' + value + '"}', check_depth=True) == {"value": value}


def test_json_numeric_range_matches_the_consumer() -> None:
    text = '{"items":[{"value":1e999}]}'
    with pytest.raises(ResponseRefusedError) as caught:
        parse_response_json(text, check_depth=True)
    assert caught.value.reason is ResponseRefusedReason.JSON_LIMIT
    assert parse_response_json(text, check_depth=False, decimal_floats=True) == {"items": [{"value": Decimal("1e999")}]}
    assert parse_response_json("1.25", check_depth=True) == 1.25
    with pytest.raises(ResponseRefusedError) as decimal_limit:
        parse_response_json("1e999999999999999999999999", check_depth=False, decimal_floats=True)
    assert decimal_limit.value.reason is ResponseRefusedReason.JSON_LIMIT


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("NaN", MalformedResponseReason.INVALID_JSON),
        ("-Infinity", MalformedResponseReason.INVALID_JSON),
        ("1e999", ResponseRefusedReason.JSON_LIMIT),
    ],
)
def test_numeric_rejection_preserves_observable_fields_without_admitting_the_document(
    literal: str, expected: MalformedResponseReason | ResponseRefusedReason
) -> None:
    observed: list[object] = []
    with pytest.raises((MalformedResponseError, ResponseRefusedError)) as caught:
        parse_response_json('{"id":7,"value":' + literal + "}", check_depth=True, observe=observed.append)
    assert caught.value.reason is expected
    assert len(observed) == 1
    assert isinstance(observed[0], dict) and observed[0]["id"] == 7


@pytest.mark.parametrize("text", ['{"id":7,', '{"id":7,"id":8}'])
def test_incomplete_or_ambiguous_json_has_no_structural_observation(text: str) -> None:
    observed: list[object] = []
    with pytest.raises((MalformedResponseError, ResponseRefusedError)):
        parse_response_json(text, check_depth=True, observe=observed.append)
    assert observed == []
