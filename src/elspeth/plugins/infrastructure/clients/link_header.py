"""RFC 8288 recipient grammar. No retention or request policy lives here."""

import re
from dataclasses import dataclass

from elspeth.contracts.uri import UriReference, parse_uri_reference

# Bound scanner and query-field work even when evidence cannot be retained.
LINK_PARSE_CAP = 65536
_TOKEN = r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+"
_PARAMETER = re.compile(rf';[ \t]*({_TOKEN})[ \t]*(?:=[ \t]*({_TOKEN}|"(?:[^"\\]|\\.)*"))?')
_REGISTERED = re.compile(r"[A-Za-z][A-Za-z0-9.-]*")


class LinkGrammarError(ValueError):
    """Malformed page evidence."""


class LinkParseLimit(Exception):
    """The field exceeds the CPU budget. No grammar verdict is available."""


@dataclass(frozen=True, slots=True)
class RelationType:
    name: str
    extension: UriReference | None


@dataclass(frozen=True, slots=True)
class LinkParam:
    name: str
    value: str | None


@dataclass(frozen=True, slots=True)
class LinkValue:
    target: UriReference
    relations: tuple[RelationType, ...]
    params: tuple[LinkParam, ...]
    span: tuple[int, int]
    raw: str
    has_tab: bool
    ascii_only: bool


@dataclass(frozen=True, slots=True)
class LinkHeader:
    values: tuple[LinkValue, ...]
    raw: str
    has_tab: bool


def _relations(value: str | None) -> tuple[RelationType, ...]:
    if not value or value.startswith(" ") or value.endswith(" "):
        raise LinkGrammarError("invalid relation list")
    result = []
    for name in re.split(" +", value):
        extension = None
        if not _REGISTERED.fullmatch(name):
            extension = parse_uri_reference(name)
            if not extension.scheme:
                raise LinkGrammarError("invalid extension relation")
        result.append(RelationType(name, extension))
    return tuple(result)


def _scan(raw: str) -> LinkHeader:
    values: list[LinkValue] = []
    pos = 0
    while pos < len(raw):
        start = pos
        while pos < len(raw) and raw[pos] in " \t":
            pos += 1
        if pos == len(raw) or raw[pos] == ",":
            pos += 1
            continue
        left = pos
        if raw[pos] != "<":
            raise LinkGrammarError("missing target")
        end = raw.index(">", pos + 1)
        target = parse_uri_reference(raw[pos + 1 : end], allow_scoped_host=True)
        pos = end + 1
        params = []
        relations: tuple[RelationType, ...] = ()
        while True:
            while pos < len(raw) and raw[pos] in " \t":
                pos += 1
            parameter = _PARAMETER.match(raw, pos)
            if not parameter:
                break
            pos = parameter.end()
            name, value = parameter.groups()
            if value and value.startswith('"'):
                value = re.sub(r"\\(.)", r"\1", value[1:-1])
            name = name.lower()
            if name == "rel" and not relations:
                relations = _relations(value)
            params.append(LinkParam(name, value))
        if not relations or (pos < len(raw) and raw[pos] != ","):
            raise LinkGrammarError("missing relation or trailing data")
        item = raw[left:pos].rstrip(" \t")
        values.append(LinkValue(target, relations, tuple(params), (left, left + len(item)), item, "\t" in raw[start:pos], item.isascii()))
        pos += 1
    return LinkHeader(tuple(values), raw, "\t" in raw)


def parse_link_header(raw: str) -> LinkHeader:
    if len(raw) > LINK_PARSE_CAP:
        raise LinkParseLimit
    # HTTPX combines field lines with ", ", including a final empty line.
    if raw.startswith(" ") or (raw.endswith(" ") and not raw.rstrip(" \t").endswith(",")):
        raise LinkGrammarError("outer whitespace")
    if any((ord(c) < 32 and c != "\t") or ord(c) == 127 for c in raw):
        raise LinkGrammarError("control character")
    try:
        return _scan(raw)
    except ValueError as exc:
        raise LinkGrammarError("malformed Link field") from exc
