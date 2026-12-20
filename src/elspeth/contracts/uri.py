"""RFC 3986 URI references. Preserve delimiters, absent fields and wire spelling."""

import re
from dataclasses import dataclass
from ipaddress import IPv6Address
from typing import Literal
from urllib.parse import parse_qsl

_UNRESERVED_SUB = r"a-zA-Z0-9._~!$&'()*+,;=\-"
_ATOM = rf"(?:[{_UNRESERVED_SUB}]|%[0-9A-Fa-f]{{2}})"
_PATH = re.compile(rf"(?:{_ATOM}|[:@/])*")
_QUERY = re.compile(rf"(?:{_ATOM}|[:@/?])*")
_AUTHORITY = re.compile(rf"(?:(?P<user>(?:{_ATOM}|:)*)@)?(?P<host>\[[^\]]+\]|{_ATOM}*)(?::(?P<port>[0-9]*))?")
_FUTURE = re.compile(rf"[vV][a-fA-F0-9]+\.[{_UNRESERVED_SUB}:]+")
_SCHEME = re.compile("[a-zA-Z][a-zA-Z0-9+.\\-]*:")


@dataclass(frozen=True, slots=True)
class UriReference:
    raw: str
    scheme: str
    userinfo: str | None
    host_kind: Literal["name", "ipv6", "future"] | None
    host: str | None
    port: str | None
    path: str
    query: str | None
    fragment: str | None
    fields: tuple[tuple[str, str], ...]
    field_count: int
    query_has_comma: bool


def parse_uri_reference(raw: str) -> UriReference:
    base, hash_mark, fragment = raw.partition("#")
    base, question, query = base.partition("?")
    scheme = ""
    if match := _SCHEME.match(base):
        scheme, base = base[: match.end() - 1], base[match.end() :]
    elif ":" in base.partition("/")[0]:
        raise ValueError("invalid relative first segment")
    user = host = port = None
    kind: Literal["name", "ipv6", "future"] | None = None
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
            else:
                if "%" in host:
                    raise ValueError("invalid IP literal")
                IPv6Address(host)
                kind = "ipv6"
    if not _PATH.fullmatch(base) or not _QUERY.fullmatch(query) or not _QUERY.fullmatch(fragment):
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
        query.count("&") + 1 if query else 0,
        "," in query,
    )
