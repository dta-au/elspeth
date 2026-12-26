"""The form of a web address that a record may hold.

The HTTP clients record each address that they ask in this form, and the run
settings hold the fixed address of a step in the same one.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import SplitResult, parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.security import fingerprint_key_available, secret_fingerprint

# Well-known sensitive headers (exact match, case-insensitive).
# Checked first for O(1) lookup before falling back to word matching.
SENSITIVE_HEADERS_EXACT = frozenset(
    {
        # Request headers
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "api-key",
        "x-auth-token",
        "x-access-token",
        "x-csrf-token",
        "x-xsrf-token",
        "ocp-apim-subscription-key",
        # Response headers
        "set-cookie",
        "www-authenticate",
        "proxy-authenticate",
    }
)

# Words that indicate sensitive content when they appear as complete
# delimiter-separated segments in header names.
# e.g. "X-Auth-Token" splits to {"x","auth","token"} → matches "auth","token"
# but "X-Author" splits to {"x","author"} → no match (avoids false positives)
SENSITIVE_HEADER_WORDS = frozenset(
    {
        "auth",
        "authkey",
        "authtoken",
        "accesstoken",
        "apikey",
        "authorization",
        "key",
        "secret",
        "token",
        "password",
        "credential",
    }
)

SENSITIVE_QUERY_PARAM_WORDS = SENSITIVE_HEADER_WORDS | frozenset({"sig", "signature", "pwd", "pass", "sid"})

# Query redaction is an audit-safety boundary, not an unbounded parser. These
# budgets prevent attacker-controlled URLs and redirect Location values from
# forcing one expensive fingerprint per query field before the HTTP call is
# recorded.
MAX_AUDIT_QUERY_FIELDS = 256
MAX_AUDIT_QUERY_CHARS = 4096
MAX_AUDIT_QUERY_FINGERPRINTS = 64
_QUERY_REDACTION_SENTINEL_KEY = "__elspeth_query_redacted"
_QUERY_REDACTION_SENTINEL_VALUE = "too_many_fields"


def query_redaction_sentinel() -> dict[str, str | int | float]:
    return {_QUERY_REDACTION_SENTINEL_KEY: _QUERY_REDACTION_SENTINEL_VALUE}


def _query_redaction_sentinel_string() -> str:
    return urlencode(query_redaction_sentinel())


def too_many_sensitive_query_params(names: list[str]) -> bool:
    sensitive_count = 0
    for name in names:
        if is_sensitive_query_param(name):
            sensitive_count += 1
            if sensitive_count > MAX_AUDIT_QUERY_FINGERPRINTS:
                return True
    return False


def is_sensitive_query_param(param_name: str) -> bool:
    """Check if a query parameter name indicates sensitive content."""
    lower_name = param_name.lower()
    if lower_name in SENSITIVE_HEADERS_EXACT:
        return True
    segments = [seg for seg in re.split(r"[^a-z0-9]+", lower_name) if seg]
    if any(seg in SENSITIVE_QUERY_PARAM_WORDS for seg in segments):
        return True
    return lower_name.startswith("x") and lower_name[1:] in SENSITIVE_QUERY_PARAM_WORDS


@dataclass(frozen=True, slots=True)
class AuditedURL:
    """A URL in the form that the audit record may hold.

    With nothing hidden, ``value`` is the given URL byte for byte, without its
    fragment, which no request contains. Otherwise it does not lead to the
    resource: a part was ``withheld``, because it can hold a credential, or
    ``rewritten``, because it has an unprintable character.
    """

    value: str
    withheld: bool
    rewritten: bool

    @property
    def hidden(self) -> bool:
        return self.withheld or self.rewritten


NO_ADDRESS = AuditedURL("<redacted-http-url>", withheld=True, rewritten=False)


def fingerprint_url(url: str, *, honor_development_mode: bool = True) -> str:
    """Return a persistence-safe URL with sensitive query values fingerprinted."""
    return audited_url(url, honor_development_mode=honor_development_mode).value


def _query_fields(query: str, *, bounded: bool) -> list[tuple[tuple[int, int], str, str]]:
    """The decoded fields, each with its place in the query.

    Some servers separate fields with ``;`` too, so a sensitive name after one starts a field.
    """
    fields = parse_qsl(query, keep_blank_values=True, max_num_fields=MAX_AUDIT_QUERY_FIELDS if bounded else None)
    found: list[tuple[tuple[int, int], str, str]] = []
    segments = ((place, raw) for place, raw in enumerate(query.split("&")) if raw)
    for (place, raw), (name, value) in zip(segments, fields, strict=True):
        parts = raw.split(";")
        named = [
            index for index, part in enumerate(parts) if "=" in part and is_sensitive_query_param(unquote_plus(part.partition("=")[0]))
        ]
        if is_sensitive_query_param(name) or not named:
            found.append(((place, 0), name, value))
            continue
        # The rest belongs to the sensitive value, because a server may read it that way.
        for start, part in ((0, parts[: named[0]]), (named[0], parts[named[0] :])):
            found += [((place, start), *field) for field in parse_qsl(";".join(part), keep_blank_values=True)]
    return found


_USERINFO = (-1, 0)
_WHOLE_QUERY = (-1, 1)
# The URL parser removes these. Another control character in their place stays.
_REMOVED_BY_PARSER = str.maketrans("\t\r\n", "\x1f" * 3)


def printable(text: str) -> str:
    return text if text.isprintable() else "".join(filter(str.isprintable, text))


@dataclass(frozen=True, slots=True)
class _JudgedURL:
    """The parts of a URL, and the places of those that the record must not hold.

    ``address`` has no userinfo and no fragment. ``fields`` is None when the
    query is too large to judge field by field. A place is the same with and
    without unprintable characters, because none of them is a separator.
    """

    address: SplitResult
    fields: tuple[tuple[tuple[int, int], str, str], ...] | None
    withheld: frozenset[tuple[int, int]]
    rewritten: bool


def _judge_url(url: str, *, bounded: bool) -> _JudgedURL:
    parsed = urlsplit(url)
    # A line break or tab is removed, and a query is written with each control
    # or format character escaped. In the host or path such a character stays.
    kept = parsed.netloc + parsed.path
    rewritten = len(url) - len(printable(url)) != len(kept) - len(printable(kept))
    # urlsplit().netloc includes ``userinfo@`` while hostname/port parsing can
    # raise for malformed external input.  The last ``@`` is the RFC 3986
    # authority delimiter, so removing the prefix is both bounded and preserves
    # the original host/port spelling (including bracketed IPv6 literals).
    _userinfo, at_sign, safe_netloc = parsed.netloc.rpartition("@")
    withheld = {_USERINFO} if at_sign else set()
    parsed = parsed._replace(netloc=safe_netloc)
    try:
        fields = None if bounded and len(parsed.query) > MAX_AUDIT_QUERY_CHARS else _query_fields(parsed.query, bounded=bounded)
    except ValueError:
        fields = None
    if fields is None or (bounded and too_many_sensitive_query_params([name for _place, name, _value in fields])):
        return _JudgedURL(parsed, None, frozenset({*withheld, _WHOLE_QUERY}), rewritten)
    withheld |= {place for place, name, _value in fields if is_sensitive_query_param(name)}
    return _JudgedURL(parsed, tuple(fields), frozenset(withheld), rewritten)


def clean_url(url: str, instead: Callable[[str, str], str | None], *, bounded: bool) -> AuditedURL:
    """Hide what the audit record must not hold, and say whether there was anything.

    Userinfo and fragments are never required to identify an HTTP resource in
    audit/output metadata.  Both can carry credentials, so remove them before
    handling the query string.

    Query names are compared after decoding, so their spelling makes no
    difference. A fragment is always left out. It is not a part of the request,
    so it does not count. An unprintable character can divide a name or the
    start of the host, so the URL is judged with and without it. Nothing of the
    URL is kept if one of these judgements withholds a part that would stay.

    ``instead`` gets the name and the value of a withheld query field, and says
    what stands in the place of the value. With None the field is left out.

    An address from a row or a response is read ``bounded``: nothing of a query
    over the limits is kept. The settings bound their own addresses.
    """
    url = url.partition("#")[0]
    judged = _judge_url(url, bounded=bounded)
    if not url.isprintable():
        try:
            forms = [_judge_url(form, bounded=bounded) for form in (url.translate(_REMOVED_BY_PARSER), printable(url))]
        except ValueError:
            return NO_ADDRESS
        if any(form.withheld - judged.withheld for form in forms):
            return NO_ADDRESS
    parsed = judged.address
    hidden = bool(judged.withheld) or judged.rewritten
    if judged.fields is None:
        return AuditedURL(urlunsplit(parsed._replace(query=_query_redaction_sentinel_string())), withheld=True, rewritten=judged.rewritten)
    if not parsed.query:
        return AuditedURL(urlunsplit(parsed) if hidden else url, withheld=bool(judged.withheld), rewritten=judged.rewritten)

    query: list[tuple[str, str]] = []
    for _place, name, value in judged.fields:
        kept = instead(name, value) if is_sensitive_query_param(name) else value
        if kept is not None:
            query.append((name, kept))

    address = urlunsplit(parsed._replace(query=urlencode(query))) if hidden else url
    return AuditedURL(address, withheld=bool(judged.withheld), rewritten=judged.rewritten)


def fingerprint_of_field(_name: str, value: str) -> str:
    """What a record holds in the place of a withheld query field."""
    return f"<fingerprint:{secret_fingerprint(value)}>"


def audited_url(url: str, *, honor_development_mode: bool = True) -> AuditedURL:
    """The address of a request for the audit record, with a fingerprint in the place of each withheld value.

    Development mode leaves the withheld fields out.
    """

    def instead(name: str, value: str) -> str | None:
        if honor_development_mode and os.environ.get("ELSPETH_ALLOW_RAW_SECRETS", "").lower() == "true":
            return None
        if not fingerprint_key_available():
            raise FrameworkBugError(
                f"Sensitive URL query parameter '{name}' cannot be fingerprinted: "
                f"ELSPETH_FINGERPRINT_KEY is not set and ELSPETH_ALLOW_RAW_SECRETS is not 'true'. "
                f"Authenticated HTTP calls require a fingerprint key for audit integrity. "
                f"Set ELSPETH_FINGERPRINT_KEY or ELSPETH_ALLOW_RAW_SECRETS=true for dev mode."
            )
        return fingerprint_of_field(name, value)

    return clean_url(url, instead, bounded=True)
