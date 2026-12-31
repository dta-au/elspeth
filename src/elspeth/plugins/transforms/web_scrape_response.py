"""Admission of untrusted HTTP response bytes before page extraction."""

from dataclasses import dataclass
from typing import Literal
from xml.parsers import expat

import httpx

from elspeth.contracts.errors import TransformErrorCategory
from elspeth.contracts.malformed_response import (
    MalformedResponseError,
    MalformedResponseReason,
    ResponseRefusedError,
    ResponseRefusedReason,
)
from elspeth.plugins.infrastructure.clients.response_text import (
    decode_representation,
    has_no_content,
    parse_response_json,
    response_media_type,
)

ResponseMode = Literal["page", "json", "xml"]
CharsetPolicy = Literal["declared_or_utf8", "utf8_only"]


class ResponseContentError(ValueError):
    """A bounded response does not satisfy its declared content contract."""

    def __init__(
        self,
        reason: TransformErrorCategory,
        code: str,
        message: str,
        *,
        refusal: ResponseRefusedReason | None = None,
        malformed: MalformedResponseReason | None = MalformedResponseReason.CONTENT_INVALID,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.code = code
        self.refusal = refusal
        self.malformed = malformed


class RecordLimitError(ResponseContentError):
    """A per-response extraction budget, preserving the row's ValueError metadata."""

    def __init__(self, message: str, *, refusal: ResponseRefusedReason) -> None:
        super().__init__("content_extraction_failed", "ValueError", message, refusal=refusal)


@dataclass(frozen=True, slots=True)
class AdmittedResponseContent:
    text: str
    content_type: str
    charset: str


class _DoctypeRefused(ValueError):
    """The XML parser does not admit declarations."""


def _reject_xml_doctype(*_args: object) -> int:
    raise _DoctypeRefused("XML document type declarations are not admitted")


def _validate_xml(text: str) -> None:
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _reject_xml_doctype
    parser.EntityDeclHandler = _reject_xml_doctype
    parser.ExternalEntityRefHandler = _reject_xml_doctype
    parser.Parse(text, True)


def admit_response_content(
    response: httpx.Response,
    *,
    mode: ResponseMode,
    page_format: Literal["markdown", "text", "raw"],
    accepted_mime_types: tuple[str, ...],
    charset_policy: CharsetPolicy,
    max_decoded_bytes: int,
) -> AdmittedResponseContent:
    """Check status, MIME, charset and syntax without replacement decoding."""
    if response.status_code not in range(200, 300) or response.status_code == 206 or has_no_content(response):
        raise ResponseContentError(
            "api_error", "unaccepted_status", f"HTTP {response.status_code} cannot be used as a complete content response", malformed=None
        )

    body = response.content
    if len(body) > max_decoded_bytes:
        raise ResponseContentError(
            "body_too_large",
            "body_too_large",
            f"decoded response exceeds max_decoded_body_bytes {max_decoded_bytes}",
            refusal=ResponseRefusedReason.SIZE_LIMIT,
        )
    if not body:
        raise ResponseContentError(
            "content_extraction_failed",
            "empty_response",
            "the HTTP response has no content",
            refusal=ResponseRefusedReason.EMPTY_BODY_NOT_EXTRACTABLE if mode == "page" else None,
            malformed=MalformedResponseReason.INVALID_JSON if mode == "json" else MalformedResponseReason.CONTENT_INVALID,
        )
    try:
        media = response_media_type(response)
    except MalformedResponseError as exc:
        raise ResponseContentError("non_text_content_type", "non_text_content_type", str(exc), malformed=exc.reason) from exc
    if media is None:
        raise ResponseContentError(
            "non_text_content_type",
            "non_text_content_type",
            "response Content-Type is absent",
            refusal=ResponseRefusedReason.CONTENT_TYPE_NOT_ALLOWED,
        )
    media_type = media.essence
    if mode == "json":
        admitted_type = media.is_json
    elif mode == "xml":
        admitted_type = media_type in {"text/xml", "application/xml"} or media_type.endswith("+xml")
    else:
        admitted_type = (
            media_type.startswith("text/")
            or media_type == "application/xhtml+xml"
            or (page_format == "raw" and media_type == "application/json")
        )
    if not admitted_type or (accepted_mime_types and media_type not in accepted_mime_types):
        raise ResponseContentError(
            "non_text_content_type",
            "non_text_content_type",
            "response Content-Type is not admitted for the configured response mode",
            refusal=ResponseRefusedReason.CONTENT_TYPE_NOT_ALLOWED,
        )

    try:
        text, charset = decode_representation(
            body,
            media,
            media="json"
            if mode == "json" or media_type == "application/json"
            else "utf8_only"
            if charset_policy == "utf8_only"
            else "text",
        )
    except ResponseRefusedError as exc:
        raise ResponseContentError("content_extraction_failed", "invalid_charset", str(exc), refusal=exc.reason) from exc
    except MalformedResponseError as exc:
        raise ResponseContentError("content_extraction_failed", "invalid_charset", str(exc), malformed=exc.reason) from exc

    if mode == "json":
        try:
            parse_response_json(text, check_depth=False, decimal_floats=True)
        except ResponseRefusedError as exc:
            raise ResponseContentError("invalid_json", "invalid_json", "response is outside JSON policy", refusal=exc.reason) from exc
        except MalformedResponseError as exc:
            raise ResponseContentError(
                "invalid_json",
                "invalid_json",
                "response is not strict JSON",
                malformed=exc.reason,
            ) from exc
    elif mode == "xml":
        try:
            _validate_xml(text)
        except (ValueError, expat.ExpatError) as exc:
            raise ResponseContentError(
                "content_extraction_failed",
                "invalid_xml",
                "response is not safe well-formed XML",
                refusal=ResponseRefusedReason.XML_DOCTYPE if isinstance(exc, _DoctypeRefused) else None,
            ) from exc

    return AdmittedResponseContent(text=text, content_type=media_type, charset=charset)
