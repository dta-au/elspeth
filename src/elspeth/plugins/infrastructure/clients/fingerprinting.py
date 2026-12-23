"""Shared HMAC header fingerprinting for audit recording.

Extracted from AuditedHTTPClient to be reusable by any client that records
HTTP calls to the audit trail (e.g., DataverseClient callers). Both
AuditedHTTPClient and direct-httpx callers import from this module.

The fingerprinting logic ensures:
1. Raw secrets (bearer tokens, API keys) are NEVER stored in the audit trail
2. Different credentials produce different fingerprints (HMAC-SHA256)
3. Replay/verify can distinguish requests by credential identity
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum, auto
from urllib.parse import SplitResult, parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

import httpx

from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.http_header_values import is_admissible_http_header_value
from elspeth.plugins.infrastructure.clients.link_header import LinkGrammarError, LinkHeader, LinkParseLimit, LinkValue, parse_link_header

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
_OPERATION_RESPONSE_HEADERS = frozenset({"azure-asyncoperation", "operation-location"})
_URL_BEARING_RESPONSE_HEADERS = frozenset({"content-location", "location"}) | _OPERATION_RESPONSE_HEADERS
_HTTP_WHITESPACE = re.compile(r"[ \t\r\n\f\v]+")
_HTTP_URL_IN_TEXT = re.compile(r"https?://\S+", re.IGNORECASE)
# Query keys whose value is a navigable capability (a session, an OAuth state,
# or an opaque continuation handle) rather than a credential word. A URL that
# carries one cannot be persisted as-is, and cannot be fingerprinted in place
# when the URL itself must stay navigable, so callers refuse or redact it.
_CAPABILITY_QUERY_KEYS = frozenset({"cursor", "continuation", "next_token", "page_token", "session", "state"})


class LinkRetention(Enum):
    AUDIT_BOUND = auto()
    LINK_RELATION = auto()
    LINK_PARAMETERS = auto()
    LINK_WHITESPACE = auto()
    CAPABILITY_QUERY = auto()
    QUERY_FIELDS = auto()
    EMPTY_QUERY_KEY = auto()
    REPLAY_UNSAFE = auto()


@dataclass(frozen=True, slots=True)
class Retained:
    value: str


@dataclass(frozen=True, slots=True)
class NotRetained:
    limit: LinkRetention
    request_side: bool = False


# A reader ignores the parameters and relations that it does not know (RFC 8288).
# ``retain_link`` gives these limits last, so nothing else is wrong with the link.
IGNORED_LINK_LIMITS = frozenset({LinkRetention.LINK_PARAMETERS, LinkRetention.LINK_RELATION})
_LEFT_OUT = "not-retained"


@dataclass(frozen=True, slots=True)
class LinkAssessment:
    raw: str
    header: LinkHeader | LinkGrammarError | LinkParseLimit
    evidence: tuple[Retained | NotRetained, ...]

    @property
    def audited(self) -> str:
        """The field for the audit record, which leads to the same evidence as the received one."""
        if not isinstance(self.header, LinkHeader):
            return self.raw
        written, end = "", 0
        for item in self.header.values:
            start, stop = item.span
            written += self.raw[end:start] + _audited_link(item)
            end = stop
        return written + self.raw[end:]

    @property
    def exact(self) -> bool:
        return (
            isinstance(self.header, LinkHeader)
            and len(self.audited) <= MAX_AUDIT_QUERY_CHARS
            and not self.header.has_tab
            and all(isinstance(item, Retained) or item.limit in IGNORED_LINK_LIMITS for item in self.evidence)
        )


def is_capability_query_param(name: str) -> bool:
    """Return whether a query key carries a navigable capability value."""
    return name.lower() in _CAPABILITY_QUERY_KEYS


def _has_other_parameters(item: LinkValue) -> bool:
    # Only the first rel was screened. Never retain an ignored later parameter.
    return len(item.params) != 1 or item.params[0].name != "rel" or not item.ascii_only


def is_next_link(item: LinkValue) -> bool:
    """Whether the link names the next page of this page; with ``anchor`` it belongs to another one."""
    return not _is_anchored(item) and any(relation.name.casefold() == "next" for relation in item.relations)


def _is_anchored(item: LinkValue) -> bool:
    return any(param.name == "anchor" for param in item.params)


def _audited_link(item: LinkValue) -> str:
    """The link without its fragment, and with a marker for each parameter or relation left out."""
    fragment = item.target.fragment
    target = item.target.raw if fragment is None else item.target.raw[: -len(fragment) - 1]
    relations = [relation.name if relation.name.isalpha() and not _is_anchored(item) else _LEFT_OUT for relation in item.relations]
    if _has_other_parameters(item):
        return f'<{target}>; rel="{" ".join(relations)}"; {_LEFT_OUT}'
    if _LEFT_OUT in relations:
        return f'<{target}>; rel="{" ".join(relations)}"'
    # The value starts with "<" and its target.
    return "<" + target + item.raw[1 + len(item.target.raw) :]


def retain_link(item: LinkValue) -> Retained | NotRetained:
    """A navigable target must survive audit without a hidden part, in either client mode."""
    if item.has_tab:
        return NotRetained(LinkRetention.LINK_WHITESPACE)
    uri = item.target
    if uri.host_kind == "scoped":
        return NotRetained(LinkRetention.REPLAY_UNSAFE)
    audited = _audited_link(item)
    if len(audited) > MAX_AUDIT_QUERY_CHARS:
        return NotRetained(LinkRetention.AUDIT_BOUND)
    if uri.field_count > MAX_AUDIT_QUERY_FIELDS:
        return NotRetained(LinkRetention.QUERY_FIELDS)
    # RFC 3986 allows either case. The replay URL reader accepts only lowercase v.
    if uri.host_kind == "future" and uri.host is not None and uri.host.startswith("V"):
        return NotRetained(LinkRetention.REPLAY_UNSAFE)
    # These values are never navigable after fingerprinting. Classify them from the
    # parsed fields, independently of whether the client has a fingerprint key.
    if any(is_sensitive_query_param(key) or is_capability_query_param(key) for key, _ in uri.record_query_fields(MAX_AUDIT_QUERY_CHARS)):
        return NotRetained(LinkRetention.CAPABILITY_QUERY)
    if any(not key for key, _ in uri.fields):
        return NotRetained(LinkRetention.EMPTY_QUERY_KEY)
    # The last part that ``audited_url`` hides. The checks above cover the others.
    if uri.userinfo is not None:
        return NotRetained(LinkRetention.REPLAY_UNSAFE, request_side=True)
    if _has_other_parameters(item):
        return NotRetained(LinkRetention.LINK_PARAMETERS)
    if any(not relation.name.isalpha() for relation in item.relations):
        return NotRetained(LinkRetention.LINK_RELATION)
    return Retained(audited)


def assess_links(raw: str, response: httpx.Response | None = None, *, honor_development_mode: bool = True) -> LinkAssessment:
    """Reuse only the same field assessment under the same client policy."""
    key = "elspeth_link_assessment" if honor_development_mode else "elspeth_link_assessment_strict"
    if response is not None and key in response.extensions:
        cached = response.extensions[key]
        if isinstance(cached, LinkAssessment) and cached.raw == raw:
            return cached
    try:
        header = parse_link_header(raw)
    except (LinkGrammarError, LinkParseLimit) as error:
        assessment = LinkAssessment(raw, type(error)(), ())
    else:
        evidence = tuple(retain_link(item) for item in header.values)
        assessment = LinkAssessment(raw, header, evidence)
    if response is not None:
        response.extensions[key] = assessment
    return assessment


def safe_link_header_for_audit(value: str, *, response: httpx.Response | None = None, honor_development_mode: bool = True) -> str:
    assessment = assess_links(value, response, honor_development_mode=honor_development_mode)
    if assessment.exact:
        return assessment.audited
    return "<redacted-http-link>" if value.isascii() else NOT_RETAINED_NON_ASCII_HEADER_VALUE


def _query_redaction_sentinel() -> dict[str, str | int | float]:
    return {_QUERY_REDACTION_SENTINEL_KEY: _QUERY_REDACTION_SENTINEL_VALUE}


def _query_redaction_sentinel_string() -> str:
    return urlencode(_query_redaction_sentinel())


def _too_many_sensitive_query_params(names: list[str]) -> bool:
    sensitive_count = 0
    for name in names:
        if is_sensitive_query_param(name):
            sensitive_count += 1
            if sensitive_count > MAX_AUDIT_QUERY_FINGERPRINTS:
                return True
    return False


def _param_payload_too_large(params: Mapping[str, str | int | float]) -> bool:
    return any(len(key) + len(str(value)) > MAX_AUDIT_QUERY_CHARS for key, value in params.items())


def is_sensitive_header(header_name: str) -> bool:
    """Check if a header name indicates sensitive content.

    Uses delimiter-separated word matching to avoid false positives from
    broad substring matching (e.g. "key" in "monkey", "auth" in "author"),
    while still catching common compact forms like ``apikey`` and
    ``authkey``.

    Args:
        header_name: Header name to check

    Returns:
        True if header likely contains secrets
    """
    lower_name = header_name.lower()
    if lower_name in SENSITIVE_HEADERS_EXACT:
        return True
    segments = [seg for seg in re.split(r"[^a-z0-9]+", lower_name) if seg]
    if any(seg in SENSITIVE_HEADER_WORDS for seg in segments):
        return True
    return lower_name.startswith("x") and lower_name[1:] in SENSITIVE_HEADER_WORDS


def _refused_header_fingerprint(value: object) -> str:
    """Use the standard credential identity where the input is UTF-8 text."""
    from elspeth.core.security import secret_fingerprint

    if type(value) is str:
        if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            material = value.encode("utf-8", "surrogatepass").hex()
            return f"<surrogate-fingerprint:{secret_fingerprint(material)}>"
        return f"<fingerprint:{secret_fingerprint(value)}>"
    if type(value) is bytes:
        return f"<bytes-fingerprint:{secret_fingerprint(value.hex())}>"
    return "<invalid-header-type>"


def fingerprint_headers(
    headers: dict[str, str],
    *,
    force_fingerprint_names: frozenset[str] = frozenset(),
    honor_development_mode: bool = True,
) -> dict[str, str]:
    """Fingerprint sensitive request headers for audit recording.

    Sensitive headers (auth, api keys, tokens) are replaced with HMAC
    fingerprints so that:
    1. Raw secrets are NEVER stored in the audit trail
    2. Different credentials produce different fingerprints
    3. Replay/verify can distinguish requests by credential identity

    In dev mode (ELSPETH_ALLOW_RAW_SECRETS=true), sensitive headers are
    removed entirely (no fingerprint key required), except for caller-declared
    forced headers, which require HMAC fingerprints in every mode to preserve
    request identity without exposing low-entropy values.

    Args:
        headers: Full headers dict
        force_fingerprint_names: Casefolded header names whose values must be
            included as HMAC fingerprints, including in development mode.

    Returns:
        Headers dict with sensitive values fingerprinted (or removed in dev mode)

    Raises:
        FrameworkBugError: If sensitive header exists but no fingerprint key
            is configured and dev mode is not enabled, or a forced header exists
            without a fingerprint key in any mode.
    """
    from elspeth.core.security import get_fingerprint_key, secret_fingerprint

    # Check if fingerprint key is available
    allow_raw = honor_development_mode and os.environ.get("ELSPETH_ALLOW_RAW_SECRETS", "").lower() == "true"

    try:
        get_fingerprint_key()
        have_key = True
    except ValueError:
        have_key = False

    result: dict[str, str] = {}

    for k, v in headers.items():
        if not is_admissible_http_header_value(v):
            # Bind refused fields to their request identity before dispatch.
            forced = k.casefold() in force_fingerprint_names
            sensitive = is_sensitive_header(k)
            if sensitive and allow_raw and not forced:
                continue
            if have_key:
                result[k] = _refused_header_fingerprint(v)
            elif forced or sensitive:
                raise FrameworkBugError("Configured request headers require ELSPETH_FINGERPRINT_KEY")
            else:
                result[k] = "<invalid-header-value>"
            continue
        if k.casefold() in force_fingerprint_names:
            if have_key:
                result[k] = f"<fingerprint:{secret_fingerprint(v)}>"
            else:
                raise FrameworkBugError("Configured request headers require ELSPETH_FINGERPRINT_KEY")
        elif is_sensitive_header(k):
            if allow_raw:
                # Dev mode: remove header (don't store secrets, don't require key)
                pass
            elif have_key:
                # Fingerprint the sensitive value
                fp = secret_fingerprint(v)
                result[k] = f"<fingerprint:{fp}>"
            else:
                # No key and not dev mode — config error that prevents auditable operation.
                raise FrameworkBugError(
                    f"Sensitive header '{k}' cannot be fingerprinted: "
                    f"ELSPETH_FINGERPRINT_KEY is not set and ELSPETH_ALLOW_RAW_SECRETS is not 'true'. "
                    f"Authenticated HTTP calls require a fingerprint key for audit integrity. "
                    f"Set ELSPETH_FINGERPRINT_KEY or ELSPETH_ALLOW_RAW_SECRETS=true for dev mode."
                )
        else:
            # Non-sensitive header: include as-is
            result[k] = v

    return result


NOT_RETAINED_NON_ASCII_HEADER_VALUE = "<not-retained-non-ascii-header-value>"


def safe_http_error_text(message: str) -> str:
    """The text of an HTTP error for a record or a row reason, with each address as the audit record holds it."""

    def sanitize_match(match: re.Match[str]) -> str:
        candidate = match.group(0)
        try:
            return fingerprint_url(candidate)
        except (ValueError, UnicodeError, FrameworkBugError):
            # Audit persistence must neither leak an unparseable URL nor mask
            # the original transport exception with a sanitization failure.
            return "<redacted-http-url>"

    return _HTTP_URL_IN_TEXT.sub(sanitize_match, message)


@dataclass(frozen=True, slots=True)
class AuditedHeaders:
    """The received header fields, each in the form that the audit record may hold."""

    fields: tuple[tuple[str, str], ...]
    exact: bool

    def joined(self) -> dict[str, str]:
        """One value for each name; a repeated field is joined as HTTPX joins it."""
        found: dict[str, str] = {}
        for name, value in self.fields:
            found[name] = f"{found[name]}, {value}" if name in found else value
        return found


def audited_response_headers(
    fields: Iterable[tuple[str, str]], *, response: httpx.Response | None = None, honor_development_mode: bool = True
) -> AuditedHeaders:
    """Judge each received header field by itself.

    A name can come more than once. Its values are judged before anything joins
    them, because a joined value reads as one address. ``exact`` is false when a
    field is left out or a part of it is hidden. Uses the same word-boundary
    matching as request header filtering.
    """
    received = tuple(fields)
    links = [value for name, value in received if name.lower() == "link"]
    # The caller reads all links as one list, so the whole list has to pass too.
    exact = len(links) < 2 or assess_links(", ".join(links), response, honor_development_mode=honor_development_mode).exact
    found: list[tuple[str, str]] = []
    for name, value in received:
        if is_sensitive_header(name):
            exact = False
        elif name.lower() == "link":
            # The response keeps the assessment of the whole list.
            own = response if len(links) == 1 else None
            found.append((name, safe_link_header_for_audit(value, response=own, honor_development_mode=honor_development_mode)))
            # The received text can be equal to the marker, so ask the assessment.
            exact = exact and assess_links(value, own, honor_development_mode=honor_development_mode).exact
        elif not value.isascii():
            # Mark before URL fingerprinting can percent-encode a guessed charset.
            found.append((name, NOT_RETAINED_NON_ASCII_HEADER_VALUE))
            exact = False
        elif is_url_header(name):
            address = (
                _NO_ADDRESS if names_second_address(value) else audited_header_url(value, honor_development_mode=honor_development_mode)
            )
            if address.rewritten and not address.withheld and name.lower() in _OPERATION_RESPONSE_HEADERS:
                # A control character makes the address unusable, and replay repeats that.
                address = AuditedURL(value.partition("#")[0], withheld=False, rewritten=False)
            found.append((name, address.value))
            exact = exact and not address.hidden
        else:
            found.append((name, value))
    return AuditedHeaders(tuple(found), exact)


def filter_response_headers(fields: Iterable[tuple[str, str]]) -> dict[str, str]:
    """The received header fields for an audit record, without the sensitive ones."""
    return audited_response_headers(fields).joined()


def is_url_header(name: str) -> bool:
    """Whether the value of this response header is one URL reference."""
    return name.lower() in _URL_BEARING_RESPONSE_HEADERS


def names_second_address(reference: str) -> bool:
    """Whether another absolute address follows after whitespace. A valid URL reference holds no whitespace.

    Some control characters count as whitespace, so the text is read with each as a separator, and without them.
    """
    pieces = reference.split()[1:] + [_printable(piece) for piece in _HTTP_WHITESPACE.split(reference.strip())[1:]]
    try:
        return any(parsed.scheme and parsed.netloc for parsed in map(urlsplit, pieces))
    except ValueError:
        # Only the host part of an address can be this malformed.
        return True


def audited_header_url(value: str, *, honor_development_mode: bool) -> AuditedURL:
    """The URL reference of a response header for the audit record."""
    try:
        return audited_url(value, honor_development_mode=honor_development_mode)
    except (ValueError, UnicodeError, FrameworkBugError):
        # A remote response cannot force raw URL material into audit
        # evidence or mask the transport outcome when fingerprinting
        # configuration/parsing is unavailable.
        return _NO_ADDRESS


def is_sensitive_query_param(param_name: str) -> bool:
    """Check if a query parameter name indicates sensitive content."""
    lower_name = param_name.lower()
    if lower_name in SENSITIVE_HEADERS_EXACT:
        return True
    segments = [seg for seg in re.split(r"[^a-z0-9]+", lower_name) if seg]
    if any(seg in SENSITIVE_QUERY_PARAM_WORDS for seg in segments):
        return True
    return lower_name.startswith("x") and lower_name[1:] in SENSITIVE_QUERY_PARAM_WORDS


def fingerprint_params(
    params: Mapping[str, str | int | float] | None,
    *,
    honor_development_mode: bool = True,
) -> dict[str, str | int | float] | None:
    """Fingerprint sensitive query parameters for audit recording.

    Values are scalar query-parameter values (the call sites in ``http.py``
    pass ``dict[str, str | int | float]``). Sensitive values are replaced with
    a ``<fingerprint:...>`` string; non-sensitive values pass through
    unchanged. The value type is therefore statically ``str | int | float`` —
    not ``Any`` — so this builds deterministic, precisely-typed audit hash
    material rather than an untyped Tier-3 boundary.
    """
    if params is None:
        return None
    if len(params) > MAX_AUDIT_QUERY_FIELDS or _param_payload_too_large(params):
        return _query_redaction_sentinel()
    if _too_many_sensitive_query_params(list(params.keys())):
        return _query_redaction_sentinel()

    from elspeth.core.security import get_fingerprint_key, secret_fingerprint

    allow_raw = honor_development_mode and os.environ.get("ELSPETH_ALLOW_RAW_SECRETS", "").lower() == "true"

    try:
        get_fingerprint_key()
        have_key = True
    except ValueError:
        have_key = False

    result: dict[str, str | int | float] = {}

    for k, v in params.items():
        if is_sensitive_query_param(k):
            if allow_raw:
                continue
            if have_key:
                fp = secret_fingerprint(str(v))
                result[k] = f"<fingerprint:{fp}>"
                continue
            raise FrameworkBugError(
                f"Sensitive query parameter '{k}' cannot be fingerprinted: "
                f"ELSPETH_FINGERPRINT_KEY is not set and ELSPETH_ALLOW_RAW_SECRETS is not 'true'. "
                f"Authenticated HTTP calls require a fingerprint key for audit integrity. "
                f"Set ELSPETH_FINGERPRINT_KEY or ELSPETH_ALLOW_RAW_SECRETS=true for dev mode."
            )
        result[k] = v

    return result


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


_NO_ADDRESS = AuditedURL("<redacted-http-url>", withheld=True, rewritten=False)


def fingerprint_url(url: str, *, honor_development_mode: bool = True) -> str:
    """Return a persistence-safe URL with sensitive query values fingerprinted."""
    return audited_url(url, honor_development_mode=honor_development_mode).value


def _query_fields(query: str) -> list[tuple[tuple[int, int], str, str]]:
    """The decoded fields, each with its place in the query.

    Some servers separate fields with ``;`` too, so a sensitive name after one starts a field.
    """
    fields = parse_qsl(query, keep_blank_values=True, max_num_fields=MAX_AUDIT_QUERY_FIELDS)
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


def _printable(text: str) -> str:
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


def _judge_url(url: str) -> _JudgedURL:
    parsed = urlsplit(url)
    # A line break or tab is removed, and a query is written with each control
    # or format character escaped. In the host or path such a character stays.
    kept = parsed.netloc + parsed.path
    rewritten = len(url) - len(_printable(url)) != len(kept) - len(_printable(kept))
    # urlsplit().netloc includes ``userinfo@`` while hostname/port parsing can
    # raise for malformed external input.  The last ``@`` is the RFC 3986
    # authority delimiter, so removing the prefix is both bounded and preserves
    # the original host/port spelling (including bracketed IPv6 literals).
    _userinfo, at_sign, safe_netloc = parsed.netloc.rpartition("@")
    withheld = {_USERINFO} if at_sign else set()
    parsed = parsed._replace(netloc=safe_netloc)
    try:
        fields = _query_fields(parsed.query) if len(parsed.query) <= MAX_AUDIT_QUERY_CHARS else None
    except ValueError:
        fields = None
    if fields is None or _too_many_sensitive_query_params([name for _place, name, _value in fields]):
        return _JudgedURL(parsed, None, frozenset({*withheld, _WHOLE_QUERY}), rewritten)
    withheld |= {place for place, name, _value in fields if is_sensitive_query_param(name)}
    return _JudgedURL(parsed, tuple(fields), frozenset(withheld), rewritten)


def audited_url(url: str, *, honor_development_mode: bool = True) -> AuditedURL:
    """Hide what the audit record must not hold, and say whether there was anything.

    Userinfo and fragments are never required to identify an HTTP resource in
    audit/output metadata.  Both can carry credentials, so remove them before
    handling the query string.

    Query names are compared after decoding, so their spelling makes no
    difference. A fragment is always left out. It is not a part of the request,
    so it does not count. An unprintable character can divide a name or the
    start of the host, so the URL is judged with and without it. Nothing of the
    URL is kept if one of these judgements withholds a part that would stay.
    """
    url = url.partition("#")[0]
    judged = _judge_url(url)
    if not url.isprintable():
        try:
            forms = [_judge_url(form) for form in (url.translate(_REMOVED_BY_PARSER), _printable(url))]
        except ValueError:
            return _NO_ADDRESS
        if any(form.withheld - judged.withheld for form in forms):
            return _NO_ADDRESS
    parsed = judged.address
    hidden = bool(judged.withheld) or judged.rewritten
    if judged.fields is None:
        return AuditedURL(urlunsplit(parsed._replace(query=_query_redaction_sentinel_string())), withheld=True, rewritten=judged.rewritten)
    if not parsed.query:
        return AuditedURL(urlunsplit(parsed) if hidden else url, withheld=bool(judged.withheld), rewritten=judged.rewritten)

    from elspeth.core.security import get_fingerprint_key, secret_fingerprint

    allow_raw = honor_development_mode and os.environ.get("ELSPETH_ALLOW_RAW_SECRETS", "").lower() == "true"

    try:
        get_fingerprint_key()
        have_key = True
    except ValueError:
        have_key = False

    fingerprinted_query: list[tuple[str, str]] = []
    for _place, k, v in judged.fields:
        if is_sensitive_query_param(k):
            if allow_raw:
                continue
            if have_key:
                fp = secret_fingerprint(v)
                fingerprinted_query.append((k, f"<fingerprint:{fp}>"))
                continue
            raise FrameworkBugError(
                f"Sensitive URL query parameter '{k}' cannot be fingerprinted: "
                f"ELSPETH_FINGERPRINT_KEY is not set and ELSPETH_ALLOW_RAW_SECRETS is not 'true'. "
                f"Authenticated HTTP calls require a fingerprint key for audit integrity. "
                f"Set ELSPETH_FINGERPRINT_KEY or ELSPETH_ALLOW_RAW_SECRETS=true for dev mode."
            )
        fingerprinted_query.append((k, v))

    value = urlunsplit(parsed._replace(query=urlencode(fingerprinted_query))) if hidden else url
    return AuditedURL(value, withheld=bool(judged.withheld), rewritten=judged.rewritten)
