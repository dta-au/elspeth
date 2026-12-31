"""Strict character decoding for received HTTP representations."""

import codecs
import json
import math
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import httpx

from elspeth.contracts.json_parser import _reject_duplicate_keys, _reject_overflow_float, check_json_depth
from elspeth.contracts.malformed_response import (
    MalformedResponseError,
    MalformedResponseReason,
    ResponseRefusedError,
    ResponseRefusedReason,
)

_TOKEN = r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+"
_MEDIA = re.compile(rf"({_TOKEN})/({_TOKEN})")
_PARAM = re.compile(rf';[ \t]*(?:({_TOKEN})=({_TOKEN}|"(?:[^"\\]|\\.)*")[ \t]*)?')
_INVALID_FIELD_CHAR = re.compile(r"[^\t\x20-\x7e\x80-\xff]")
_CHARSET_LABEL = re.compile(r"[a-zA-Z0-9!#$%&'+^_`{}~-]{1,40}")
# Resolve only explicit labels. Python's codec lookup normalizes arbitrary
# punctuation, which can silently turn an unknown label into a supported one.
_CHARSETS = {
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "utf_8": "utf-8",
    "us-ascii": "ascii",
    "ascii": "ascii",
    "iso-8859-1": "iso8859-1",
    "iso8859-1": "iso8859-1",
    "iso_8859-1": "iso8859-1",
    "latin1": "iso8859-1",
    "latin-1": "iso8859-1",
    "windows-1252": "cp1252",
    "cp1252": "cp1252",
    "utf-16": "utf-16",
    "utf16": "utf-16",
    "utf-16le": "utf-16-le",
    "utf-16-le": "utf-16-le",
    "utf-16be": "utf-16-be",
    "utf-16-be": "utf-16-be",
}


class ResponseAdmissionError(Exception):
    """A response whose status or request method precludes a body."""

    def __init__(self, *, status_code: int | None = None) -> None:
        super().__init__("unaccepted_status")
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class MediaType:
    type: str
    subtype: str
    params: tuple[tuple[str, str], ...]

    @property
    def essence(self) -> str:
        return f"{self.type}/{self.subtype}"

    @property
    def is_json(self) -> bool:
        return self.essence == "application/json" or self.subtype.endswith("+json")


def response_media_type(response: httpx.Response) -> MediaType | None:
    """Read the singleton field as octets, even when HTTPX guessed UTF-8."""
    fields = [value for name, value in response.headers.raw if name.lower() == b"content-type"]
    if not fields:
        return None
    if len(fields) != 1:
        raise MalformedResponseError("multiple response Content-Type fields", reason=MalformedResponseReason.MEDIA_TYPE_INVALID)
    return parse_media_type(fields[0].decode("latin-1"))


def parse_media_type(raw: str) -> MediaType:
    """RFC 9110 media type with optional parameter slots and quoted obs-text."""
    raw = raw.strip(" \t")
    media, _, _ = raw.partition(";")
    essence = _MEDIA.fullmatch(media.rstrip(" \t"))
    if essence is None or _INVALID_FIELD_CHAR.search(raw):
        raise MalformedResponseError("invalid response Content-Type", reason=MalformedResponseReason.MEDIA_TYPE_INVALID)
    pos = len(media)
    parameters = []
    while pos < len(raw):
        match = _PARAM.match(raw, pos)
        if not match:
            raise MalformedResponseError("invalid Content-Type parameter", reason=MalformedResponseReason.MEDIA_TYPE_INVALID)
        pos = match.end()
        name, value = match.groups()
        if name is not None:
            if value.startswith('"'):
                value = re.sub(r"\\(.)", r"\1", value[1:-1])
            parameters.append((name.lower(), value))
    return MediaType(essence[1].lower(), essence[2].lower(), tuple(parameters))


def _declared_charset(parameters: tuple[tuple[str, str], ...]) -> str | None:
    declared = None
    for name, value in parameters:
        if name == "charset":
            if declared is not None or not _CHARSET_LABEL.fullmatch(value):
                raise MalformedResponseError("invalid charset parameter", reason=MalformedResponseReason.CHARSET_LABEL_INVALID)
            declared = value.lower()
            # Reject a supported spelling with stray trailing punctuation
            # (such as utf-8!). Never decode with the stripped spelling.
            if declared not in _CHARSETS and declared.rstrip("!#$%&'+^_`{}~-") in _CHARSETS:
                raise MalformedResponseError("invalid charset spelling", reason=MalformedResponseReason.CHARSET_LABEL_INVALID)
    return declared


def has_no_content(response: httpx.Response) -> bool:
    """RFC 9110 responses whose metadata cannot describe a transmitted body."""
    if 100 <= response.status_code < 200 or response.status_code in {204, 205, 304}:
        return True
    # HTTPX exposes no public presence check. Its request property raises for
    # standalone responses, while the underlying field is explicitly optional.
    request = response._request
    return request is not None and request.method == "HEAD"


def decode_response_text(response: httpx.Response, *, media: Literal["json", "text", "utf8_only"]) -> str:
    if has_no_content(response):
        raise ResponseAdmissionError(status_code=response.status_code)
    return decode_representation(response.content, response_media_type(response), media=media)[0]


def decode_representation(content: bytes, media_type: MediaType | None, *, media: Literal["json", "text", "utf8_only"]) -> tuple[str, str]:
    """Decode strictly, attributing an encoding failure to whoever selected it."""
    declared = _declared_charset(media_type.params) if media_type is not None else None
    charset: str | None
    if declared is None:
        charset = "utf-8"
    else:
        charset = _CHARSETS[declared] if declared in _CHARSETS else None
    if media == "json" or (media_type is not None and media_type.is_json):
        # JSON mandates UTF-8. A conflicting label cannot make malformed bytes
        # look like a local allowlist refusal.
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            raise MalformedResponseError("invalid UTF-8 JSON", reason=MalformedResponseReason.CONTENT_INVALID) from None
        if charset != "utf-8":
            raise ResponseRefusedError("JSON response must use UTF-8", reason=ResponseRefusedReason.CHARSET_NOT_ALLOWED)
        return text, charset
    if charset is None:
        raise ResponseRefusedError("unsupported response charset", reason=ResponseRefusedReason.CHARSET_NOT_ALLOWED)
    if media == "utf8_only" and charset != "utf-8":
        raise ResponseRefusedError("response must use UTF-8", reason=ResponseRefusedReason.CHARSET_NOT_ALLOWED)
    # RFC 2781 §4.3 chooses big-endian without a BOM. Python's generic
    # UTF-16 decoder uses native byte order in that case.
    codec = charset
    if charset == "utf-16" and not content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        codec = "utf-16-be"
    try:
        return content.decode(codec, errors="strict"), charset
    except UnicodeDecodeError:
        if declared is None:
            raise ResponseRefusedError(
                "response cannot be decoded with default UTF-8", reason=ResponseRefusedReason.DEFAULT_CHARSET
            ) from None
        raise MalformedResponseError(
            "response bytes are invalid for the selected charset", reason=MalformedResponseReason.CONTENT_INVALID
        ) from None


def _invalid_constant(_value: str) -> None:
    raise MalformedResponseError("Malformed JSON constant", reason=MalformedResponseReason.INVALID_JSON)


def parse_response_json(
    text: str, *, check_depth: bool, decimal_floats: bool = False, observe: Callable[[object], None] | None = None
) -> Any:
    """Admit strict JSON, optionally observing the structure before numeric rejection.

    An observer receives untrusted data, including non-finite numbers. This lets
    callers inspect independent fields without parsing the response a second
    time. Ambiguous, truncated and syntactically invalid objects are never sent.
    """
    invalid_constant = False
    overflow = False

    def observe_constant(literal: str) -> float:
        nonlocal invalid_constant
        invalid_constant = True
        return float(literal)

    def observe_float(literal: str) -> float:
        nonlocal overflow
        value = float(literal)
        if not math.isfinite(value):
            overflow = True
        return value

    try:
        if check_depth:
            depth = sys.getrecursionlimit()
            if text.count("[") + text.count("{") > depth:
                check_json_depth(text, max_depth=depth)
        parsed = json.loads(
            text,
            parse_constant=_invalid_constant if observe is None else observe_constant,
            object_pairs_hook=_reject_duplicate_keys,
            parse_float=Decimal if decimal_floats else _reject_overflow_float if observe is None else observe_float,
        )
    except json.JSONDecodeError:
        raise MalformedResponseError("Malformed JSON response", reason=MalformedResponseReason.INVALID_JSON) from None
    except (ValueError, RecursionError, InvalidOperation):
        raise ResponseRefusedError("JSON duplicate key or parser limit", reason=ResponseRefusedReason.JSON_LIMIT) from None
    if observe is not None:
        observe(parsed)
    if invalid_constant:
        raise MalformedResponseError("Malformed JSON constant", reason=MalformedResponseReason.INVALID_JSON)
    if overflow:
        raise ResponseRefusedError("JSON parser numeric limit", reason=ResponseRefusedReason.JSON_LIMIT)
    return parsed
