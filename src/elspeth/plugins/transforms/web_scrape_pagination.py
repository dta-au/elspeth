"""Bounded next-page discovery for audited web scraping.

Remote links are untrusted input. Discovery never fetches: the caller must
reapply its origin and SSRF policy before dispatching every returned URL.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import httpx
import soupsieve
from pydantic import BaseModel, Field, model_validator

from elspeth.contracts.audited_url import MAX_AUDIT_QUERY_CHARS, MAX_AUDIT_QUERY_FIELDS, fingerprint_url, is_sensitive_query_param
from elspeth.contracts.errors import FrameworkBugError
from elspeth.contracts.http_policy import HTTPAuditPolicy
from elspeth.contracts.malformed_response import MalformedResponseReason, ResponseRefusedReason
from elspeth.contracts.uri import UriReference, UriReferenceLimit, parse_uri_reference, resolve_uri_reference
from elspeth.core.security.web import contains_ascii_control_character
from elspeth.plugins.infrastructure.clients import fingerprinting
from elspeth.plugins.infrastructure.clients.fingerprinting import LinkRetention, NotRetained, Retained
from elspeth.plugins.infrastructure.clients.link_header import LinkGrammarError, LinkParseLimit
from elspeth.plugins.transforms.web_scrape_html import parse_html
from elspeth.plugins.transforms.web_scrape_links import parse_html_reference
from elspeth.plugins.transforms.web_scrape_response import AdmittedResponseContent


@dataclass(frozen=True, slots=True)
class NoNext:
    pass


@dataclass(frozen=True, slots=True)
class Follow:
    target: UriReference
    audit_policy: HTTPAuditPolicy
    base: UriReference

    @property
    def url(self) -> str:
        return self.target.raw

    @property
    def audit_url(self) -> str:
        return fingerprint_url(self.url, honor_development_mode=self.audit_policy is HTTPAuditPolicy.GENERIC)


@dataclass(frozen=True, slots=True)
class Stop:
    reason: ResponseRefusedReason
    message: str
    request_side: bool = False


type Outcome = NoNext | Follow | Stop
type Evidence = tuple[Retained | NotRetained | MalformedResponseReason, ...]
type PageStop = (
    Literal["followed", "not_followed", "no_next", "cycle", "max_pages", "unaccepted_status"]
    | ResponseRefusedReason
    | MalformedResponseReason
)


class PaginationConfig(BaseModel):
    """One output row contains the bounded, ordered pages for one input row."""

    model_config = {"extra": "forbid"}

    mode: Literal["next_link_css", "link_header"] = Field(description="Discover the next URL from one CSS anchor or an HTTP Link header")
    next_link_selector: str | None = Field(default=None, min_length=1, max_length=512)
    max_pages: int = Field(default=5, ge=1, le=100)
    max_total_body_bytes: int = Field(default=10 * 1024 * 1024, ge=1, le=100 * 1024 * 1024)
    max_total_content_chars: int = Field(default=10 * 1024 * 1024, ge=1, le=100 * 1024 * 1024)
    max_total_records: int = Field(default=1000, ge=1, le=10000)
    max_elapsed_seconds: float = Field(default=120.0, gt=0, le=3600)

    @model_validator(mode="after")
    def _validate_mode(self) -> PaginationConfig:
        if self.mode not in {"next_link_css", "link_header"}:
            raise ValueError("pagination mode must be next_link_css or link_header")
        if (self.mode == "next_link_css") != (self.next_link_selector is not None):
            raise ValueError("next_link_selector is required only for next_link_css pagination")
        if self.next_link_selector is not None:
            try:
                soupsieve.compile(self.next_link_selector)
            # soupsieve.SelectorSyntaxError subclasses Exception, not
            # ValueError; it must become a ValueError so pydantic reports it.
            except (soupsieve.SelectorSyntaxError, ValueError, TypeError) as exc:
                raise ValueError("next_link_selector is not a valid CSS selector") from exc
            # soupsieve parses pseudo-elements (a::before) and at-rules but
            # cannot match them, and raises NotImplementedError.
            except NotImplementedError as exc:
                raise ValueError("next_link_selector is an unsupported CSS selector") from exc
        return self


def _audit_entry(entry: Retained | NotRetained | MalformedResponseReason) -> dict[str, str]:
    if isinstance(entry, Retained):
        return {"value": entry.value}
    if isinstance(entry, NotRetained):
        return {"reason": _LINK_LIMITS[entry.limit][0].value}
    return {"reason": entry.value}


@dataclass(frozen=True, slots=True)
class PageProvenance:
    number: int
    request_url: str
    final_url: str
    request_ref: str
    response_ref: str
    body_bytes: int
    next_source: str | None
    stop: PageStop
    selected_next_url: str | None = None
    link_evidence: Evidence = ()

    def to_audit(self) -> dict[str, str | int | None | list[dict[str, str]]]:
        return {
            "number": self.number,
            "request_url": self.request_url,
            "final_url": self.final_url,
            "request_ref": self.request_ref,
            "response_ref": self.response_ref,
            "body_bytes": self.body_bytes,
            "next_source": self.next_source,
            "selected_next_url": self.selected_next_url,
            "stop": str(self.stop),
            "link_evidence": [_audit_entry(entry) for entry in self.link_evidence],
        }


_OPAQUE_QUERY_NAMES = frozenset({"cursor", "continuation", "next_token", "page_token", "session", "state"})
_EVIDENCE_ERROR = "pagination Link header cannot be retained as exact replay evidence"
_LINK_LIMITS = {
    LinkRetention.AUDIT_BOUND: (
        ResponseRefusedReason.NOT_RETAINED_AUDIT_BOUND,
        f"over our audit bound of {MAX_AUDIT_QUERY_CHARS} characters",
    ),
    LinkRetention.LINK_RELATION: (ResponseRefusedReason.NOT_RETAINED_LINK_RELATION, "relation type outside our audit filter"),
    LinkRetention.LINK_PARAMETERS: (ResponseRefusedReason.NOT_RETAINED_LINK_PARAMETERS, "additional parameters outside our audit filter"),
    LinkRetention.LINK_WHITESPACE: (ResponseRefusedReason.NOT_RETAINED_LINK_WHITESPACE, "our audit filter excludes horizontal tabs"),
    LinkRetention.CAPABILITY_QUERY: (ResponseRefusedReason.NOT_RETAINED_CAPABILITY_QUERY, "credential or capability query field"),
    LinkRetention.QUERY_FIELDS: (
        ResponseRefusedReason.NOT_RETAINED_QUERY_FIELDS,
        f"over our audit bound of {MAX_AUDIT_QUERY_FIELDS} query fields",
    ),
    LinkRetention.EMPTY_QUERY_KEY: (ResponseRefusedReason.NOT_RETAINED_EMPTY_QUERY_KEY, "our audit filter requires named query fields"),
    LinkRetention.REPLAY_UNSAFE: (ResponseRefusedReason.NOT_RETAINED_REPLAY_UNSAFE, "URL cannot be replayed exactly"),
}


def is_disallowed_pagination_query_param(name: str) -> bool:
    """Reject values whose audit-safe replay cannot be established by name."""
    return is_sensitive_query_param(name) or name.casefold() in _OPAQUE_QUERY_NAMES


def _limited(limit: LinkRetention) -> Stop:
    reason, detail = _LINK_LIMITS[limit]
    return Stop(reason, f"pagination Link header not retained: {detail}")


def _resolve(final_url: str, reference: UriReference, audit_policy: HTTPAuditPolicy) -> Outcome:
    try:
        base = parse_uri_reference(final_url, allow_literal_query_percent=True)
    except ValueError:
        # A legacy row URL may be usable for the first fetch but unsuitable
        # as a base. Do not attribute that input to the delivering service.
        return Stop(ResponseRefusedReason.LINK_NOT_ALLOWED, "pagination base URL is not a URI", True)
    resolved = resolve_uri_reference(base, reference)
    if not resolved.raw or len(resolved.raw.encode("utf-8")) > 8192:
        return Stop(ResponseRefusedReason.LINK_NOT_ALLOWED, "pagination next URL exceeds 8192 bytes", True)
    if resolved.host_kind in ("future", "scoped"):
        return Stop(ResponseRefusedReason.LINK_NOT_ALLOWED, "pagination host is not supported", True)
    return Follow(resolved, audit_policy, base)


def _link_next(assessment: fingerprinting.LinkAssessment, final_url: str, audit_policy: HTTPAuditPolicy) -> Outcome:
    header = assessment.header
    if isinstance(header, LinkParseLimit):
        return _limited(LinkRetention.AUDIT_BOUND)
    if isinstance(header, LinkGrammarError):
        raise LinkGrammarError(_EVIDENCE_ERROR)
    candidates = [
        (value, evidence) for value, evidence in zip(header.values, assessment.evidence, strict=True) if fingerprinting.is_next_link(value)
    ]
    if not candidates:
        return NoNext()
    if len(candidates) > 1:
        return Stop(
            ResponseRefusedReason.NOT_FOLLOWED_MULTIPLE_NEXT_TARGETS,
            "pagination stopped: our paginator follows one next target; the page sent more than one",
        )
    value, verdict = candidates[0]
    if isinstance(verdict, NotRetained) and verdict.limit not in fingerprinting.IGNORED_LINK_LIMITS:
        if verdict.limit is LinkRetention.CAPABILITY_QUERY and any(
            is_disallowed_pagination_query_param(key) for key, _ in value.target.fields
        ):
            return Stop(ResponseRefusedReason.LINK_NOT_ALLOWED, _EVIDENCE_ERROR, True)
        if verdict.limit is LinkRetention.REPLAY_UNSAFE and verdict.request_side:
            return Stop(ResponseRefusedReason.LINK_NOT_ALLOWED, _EVIDENCE_ERROR, True)
        return _limited(verdict.limit)
    return _resolve(final_url, value.target, audit_policy)


def discover_next_url(
    response: httpx.Response,
    final_url: str,
    config: PaginationConfig,
    *,
    audit_policy: HTTPAuditPolicy,
    admitted: AdmittedResponseContent | None = None,
) -> Outcome:
    """Both client policies exclude sensitive keys before URL canonicalization."""
    if config.mode == "link_header":
        return _link_next(response_links(response, audit_policy), final_url, audit_policy)
    if admitted is None:
        raise FrameworkBugError("CSS pagination requires the admitted response")
    if admitted.content_type not in {"text/html", "application/xhtml+xml"}:
        return Stop(ResponseRefusedReason.CONTENT_TYPE_NOT_ALLOWED, "CSS pagination requires an HTML response")
    matches = parse_html(admitted.text).select(config.next_link_selector or "", limit=2)
    if len(matches) > 1:
        return Stop(ResponseRefusedReason.NOT_FOLLOWED_MULTIPLE_NEXT_TARGETS, "next_link_selector matched multiple elements")
    if not matches:
        return NoNext()
    attrs = matches[0].attrs
    href = attrs["href"] if "href" in attrs else None
    if type(href) is not str or not href:
        raise ValueError("next_link_selector target lacks one href")
    if contains_ascii_control_character(href):
        raise ValueError("pagination next URL contains control characters")
    try:
        reference = parse_html_reference(href)
    except UriReferenceLimit as exc:
        return Stop(ResponseRefusedReason.LINK_NOT_ALLOWED, str(exc), True)
    except ValueError as exc:
        raise ValueError("pagination next URL is malformed") from exc
    outcome = _resolve(final_url, reference, audit_policy)
    if isinstance(outcome, Follow):
        uri = outcome.target
        if len(uri.query or "") > MAX_AUDIT_QUERY_CHARS:
            return Stop(ResponseRefusedReason.LINK_NOT_ALLOWED, "next URL query exceeds audit bounds", True)
        if uri.field_count > MAX_AUDIT_QUERY_FIELDS:
            return Stop(ResponseRefusedReason.LINK_NOT_ALLOWED, "next URL has too many query fields", True)
        if any(is_disallowed_pagination_query_param(key) for key, _ in uri.fields):
            return Stop(ResponseRefusedReason.LINK_NOT_ALLOWED, "next URL has a credential or opaque cursor query name", True)
    return outcome


def response_links(response: httpx.Response, audit_policy: HTTPAuditPolicy) -> fingerprinting.LinkAssessment:
    return fingerprinting.assess_links(
        response.headers["link"] if "link" in response.headers else "",
        response=response,
        honor_development_mode=audit_policy is HTTPAuditPolicy.GENERIC,
    )


def page_link_evidence(response: httpx.Response, audit_policy: HTTPAuditPolicy) -> Evidence:
    """Record even an unusable incidental header without retaining its raw text."""
    assessment = response_links(response, audit_policy)
    if isinstance(assessment.header, LinkGrammarError):
        return (MalformedResponseReason.CONTENT_INVALID,)
    if isinstance(assessment.header, LinkParseLimit):
        return (NotRetained(LinkRetention.AUDIT_BOUND),)
    return assessment.evidence
