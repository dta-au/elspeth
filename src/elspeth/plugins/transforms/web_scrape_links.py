"""Resolve extracted HTML links before they enter persistent pipeline rows."""

from __future__ import annotations

from collections.abc import Sequence
from ipaddress import IPv4Network, IPv6Network
from string import printable
from typing import Final
from urllib.parse import quote

import httpx

from elspeth.contracts.audited_url import MAX_AUDIT_QUERY_CHARS, MAX_AUDIT_QUERY_FIELDS, is_sensitive_query_param, query_has_sensitive_field
from elspeth.contracts.errors import TransformErrorReason
from elspeth.contracts.malformed_response import ResponseRefusedReason
from elspeth.contracts.uri import UriReference, UriReferenceLimit, parse_uri_reference, resolve_uri_reference
from elspeth.core.security.web import (
    HTTPOrigin,
    SSRFBlockedError,
    contains_ascii_control_character,
    parse_http_target,
    validate_allowed_http_origin,
    validate_literal_ip_for_ssrf,
)
from elspeth.plugins.infrastructure.clients.fingerprinting import is_capability_query_param

_MAX_DISCOVERED_URL_BYTES = 8192


def validate_row_url_syntax(url: str) -> None:
    """Check the row's original spelling before any URL normalization or dispatch."""
    try:
        # Escape only non-ASCII text for the grammar check. In particular a
        # bare space or backslash must stay visible even in a Unicode URL.
        parse_uri_reference(url if url.isascii() else quote(url, safe=printable))
    except ValueError:
        raise SSRFBlockedError("Malformed HTTP row URL", kind="malformed_url") from None


def parse_html_reference(href: str) -> UriReference:
    """Accept UTF-8 HTML destinations without changing existing URI escapes."""
    if len(href) > _MAX_DISCOVERED_URL_BYTES:
        raise UriReferenceLimit("pagination next URL exceeds 8192 bytes")
    # Use the transport's IDNA and UTF-8 quoting rules only for international
    # HTML references. HTTP Link targets never pass through this conversion.
    try:
        encoded = href if href.isascii() else str(httpx.URL(href))
    except httpx.InvalidURL:
        raise ValueError("invalid HTML reference") from None
    if len(encoded) > _MAX_DISCOVERED_URL_BYTES:
        raise UriReferenceLimit("pagination next URL exceeds 8192 bytes")
    return parse_uri_reference(
        encoded,
        allow_literal_query_percent=True,
        max_query_chars=MAX_AUDIT_QUERY_CHARS,
        max_query_fields=MAX_AUDIT_QUERY_FIELDS,
    )


class RecordLinkPolicyError(ValueError):
    """A discovered link cannot be emitted as a navigable record field."""

    refusal: Final = ResponseRefusedReason.LINK_NOT_ALLOWED

    def __init__(self) -> None:
        super().__init__("discovered link is not an approved HTTP target")

    def as_reason(self) -> TransformErrorReason:
        return {"reason": "content_extraction_failed", "error_type": "ValueError", "error": str(self), "refusal": self.refusal.value}


def resolve_discovered_href(
    href: str,
    *,
    base_url: str,
    allowed_origins: Sequence[HTTPOrigin],
    allowed_ranges: Sequence[IPv4Network | IPv6Network],
) -> str:
    """Return an absolute, persistence-safe HTTP URL from an untrusted href.

    This admission is DNS-free so a replay of the search page stays offline.
    The downstream row-URL transform resolves, checks, and pins the destination
    IP again immediately before dispatch. A configured exact origin is required
    so a page cannot emit links to arbitrary hosts in the meantime.
    This only protects emitted href row values and URL metadata. The fetched
    HTML remains exact audited response evidence and may contain page tokens.
    """
    if not allowed_origins:
        raise ValueError("resolved links require http.allowed_origins")
    if not href or contains_ascii_control_character(href) or any(char == " " or char == "\\" for char in href):
        raise RecordLinkPolicyError()

    try:
        resolved = resolve_uri_reference(parse_uri_reference(base_url, allow_literal_query_percent=True), parse_html_reference(href))
        if len(resolved.raw) > _MAX_DISCOVERED_URL_BYTES or resolved.host_kind in ("future", "scoped"):
            raise RecordLinkPolicyError()
        target = parse_http_target(resolved)
        validate_allowed_http_origin(target, allowed_origins)
        validate_literal_ip_for_ssrf(target.hostname, allowed_ranges=allowed_ranges)

        # The emitted value is itself audited row data. A query token cannot be
        # fingerprinted in-place because the next HTTP request needs the real
        # value, so fail this link instead of persisting a navigable secret.
        if len(resolved.query or "") > MAX_AUDIT_QUERY_CHARS or resolved.field_count > MAX_AUDIT_QUERY_FIELDS:
            raise RecordLinkPolicyError()
        # The query is emitted exactly as the page wrote it, and some servers
        # split parameters on ';' as well as '&', so inspect both separators.
        query = resolved.record_query_fields(MAX_AUDIT_QUERY_FIELDS)
        if query_has_sensitive_field(resolved.host, resolved.query or "") or any(
            is_sensitive_query_param(name) or is_capability_query_param(name) for name, _ in query
        ):
            raise RecordLinkPolicyError()

        # Userinfo was refused by the origin gate and the fragment was dropped
        # above; nothing is left to fingerprint, and re-encoding the query
        # would make the next request differ from the href the page linked.
        return resolved.raw
    except RecordLinkPolicyError:
        raise
    except (SSRFBlockedError, TypeError, UnicodeError, ValueError):
        # Policy errors and URL parsing errors can contain the raw href. Never
        # forward their text into a TransformResult or the audit trail.
        raise RecordLinkPolicyError() from None
