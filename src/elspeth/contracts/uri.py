"""RFC 3986 URI references. Preserve delimiters, absent fields and wire spelling."""

import re
from dataclasses import dataclass, replace
from ipaddress import IPv6Address
from typing import Literal
from urllib.parse import parse_qsl

_UNRESERVED_SUB = r"a-zA-Z0-9._~!$&'()*+,;=\-"
_ATOM = rf"(?:[{_UNRESERVED_SUB}]|%[0-9A-Fa-f]{{2}})"
_PATH = re.compile(rf"(?:{_ATOM}|[:@/])*")
_QUERY = re.compile(rf"(?:{_ATOM}|[:@/?])*")
_HTML_QUERY = re.compile(rf"[{_UNRESERVED_SUB}:%@/?]*")
_AUTHORITY = re.compile(rf"(?:(?P<user>(?:{_ATOM}|:)*)@)?(?P<host>\[[^\]]+\]|{_ATOM}*)(?::(?P<port>[0-9]*))?")
_FUTURE = re.compile(rf"[vV][a-fA-F0-9]+\.[{_UNRESERVED_SUB}:]+")
_ZONE = re.compile(r"(?:[a-zA-Z0-9._~\-]|%[0-9A-Fa-f]{2})+")
_SCHEME = re.compile("[a-zA-Z][a-zA-Z0-9+.\\-]*:")
type HostKind = Literal["name", "ipv6", "future", "scoped"]


@dataclass(frozen=True, slots=True)
class HttpTarget:
    """Parsed HTTP components shared by request validation and archived replay."""

    url: str
    scheme: str
    hostname: str
    port: int
    path: str
    host_header: str
    encoded_authority: bool

    @property
    def request_identity(self) -> tuple[str, str, int, str]:
        """Effective origin and exact request target. Fragments never reach the wire."""
        return self.scheme, self.hostname.lower(), self.port, self.path.partition("#")[0]


@dataclass(frozen=True, slots=True)
class UriReference:
    raw: str
    scheme: str
    userinfo: str | None
    host_kind: HostKind | None
    host: str | None
    port: str | None
    path: str
    query: str | None
    fragment: str | None
    fields: tuple[tuple[str, str], ...]
    field_count: int
    query_has_comma: bool

    def record_query_fields(self, max_fields: int) -> tuple[tuple[str, str], ...]:
        """Emitted links must also be safe on servers accepting ';' as a separator."""
        if self.query is None or ";" not in self.query:
            return self.fields
        return tuple(parse_qsl(self.query.replace(";", "&"), keep_blank_values=True, max_num_fields=max_fields))

    @property
    def authority(self) -> str | None:
        if self.host is None:
            return None
        user = self.userinfo + "@" if self.userinfo is not None else ""
        port = ":" + self.port if self.port is not None else ""
        host = self.host if self.host_kind == "name" else f"[{self.host}]"
        return user + host + port


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 §5.2.4 for HTTP paths, keeping every empty segment."""
    absolute = path.startswith("/")
    segments = path[1:].split("/") if absolute else path.split("/")
    result: list[str] = []
    for segment in segments:
        if segment == "..":
            if result:
                result.pop()
        elif segment != ".":
            result.append(segment)
    if segments[-1] in (".", ".."):
        result.append("")
    return ("/" if absolute else "") + "/".join(result)


def resolve_uri_reference(base: UriReference, reference: UriReference) -> UriReference:
    """Resolve an HTTP navigation reference per RFC 3986 §5.2, dropping its fragment.

    The query and its derived fields travel together. Re-encoding fields would
    change the request spelling, including an explicitly empty query.
    """
    scheme = reference.scheme or base.scheme
    authority_source = query_source = reference
    path = reference.path
    if not reference.scheme and reference.host is None:
        authority_source = base
        if not path:
            path = base.path
            if reference.query is None:
                query_source = base
        elif not path.startswith("/"):
            prefix = "/" if base.host is not None and not base.path else base.path[: base.path.rfind("/") + 1]
            path = _remove_dot_segments(prefix + path)
        else:
            path = _remove_dot_segments(path)
    else:
        path = _remove_dot_segments(path)

    authority = authority_source.authority
    raw = (scheme + ":" if scheme else "") + ("//" + authority if authority is not None else "") + path
    if query_source.query is not None:
        raw += "?" + query_source.query
    return replace(
        authority_source,
        raw=raw,
        scheme=scheme,
        path=path,
        query=query_source.query,
        fragment=None,
        fields=query_source.fields,
        field_count=query_source.field_count,
        query_has_comma=query_source.query_has_comma,
    )


class UriReferenceLimit(ValueError):
    """A consumer declined an oversized input before allocating query fields."""


def parse_uri_reference(
    raw: str,
    *,
    allow_scoped_host: bool = False,
    allow_literal_query_percent: bool = False,
    max_query_chars: int | None = None,
    max_query_fields: int | None = None,
) -> UriReference:
    base, hash_mark, fragment = raw.partition("#")
    base, question, query = base.partition("?")
    if max_query_chars is not None and len(query) > max_query_chars:
        raise UriReferenceLimit("next URL query exceeds audit bounds")
    field_count = query.count("&") + 1 if query else 0
    if max_query_fields is not None and field_count > max_query_fields:
        raise UriReferenceLimit("next URL has too many query fields")
    scheme = ""
    if match := _SCHEME.match(base):
        scheme, base = base[: match.end() - 1], base[match.end() :]
    elif ":" in base.partition("/")[0]:
        raise ValueError("invalid relative first segment")
    user = host = port = None
    kind: HostKind | None = None
    if base.startswith("//"):
        authority, slash, rest = base[2:].partition("/")
        base = slash + rest
        match = _AUTHORITY.fullmatch(authority)
        if not match:
            raise ValueError("invalid authority")
        user, host, port = match.groups()
        kind = "name"
        if host.startswith("["):
            host = host[1:-1]
            if _FUTURE.fullmatch(host):
                kind = "future"
            elif allow_scoped_host and "%" in host:
                # A received Link can describe an address local to its sender.
                # Keep this distinct from a globally usable IPv6 literal.
                address, _, zone = host.partition("%")
                IPv6Address(address)
                if not _ZONE.fullmatch(zone.removeprefix("25")):
                    raise ValueError("invalid IP scope")
                kind = "scoped"
            else:
                if "%" in host:
                    raise ValueError("invalid IP literal")
                IPv6Address(host)
                kind = "ipv6"
    # An HTML href can carry a literal percent in its query (e.g. q=100%).
    # Link header references still require strict percent escapes.
    query_grammar = _HTML_QUERY if allow_literal_query_percent else _QUERY
    if not _PATH.fullmatch(base) or not query_grammar.fullmatch(query) or not _QUERY.fullmatch(fragment):
        raise ValueError("invalid URI component")
    return UriReference(
        raw,
        scheme,
        user,
        kind,
        host,
        port,
        base,
        query if question else None,
        fragment if hash_mark else None,
        tuple(parse_qsl(query, keep_blank_values=True)),
        field_count,
        "," in query,
    )
