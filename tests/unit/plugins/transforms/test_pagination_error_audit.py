"""Pagination evidence in durable transform error details."""

from contextlib import closing
from copy import deepcopy
from typing import Any
from unittest.mock import patch

import pytest
import respx

from elspeth.contracts.errors import TransformErrorReason
from elspeth.contracts.malformed_response import ResponseRefusedReason
from elspeth.contracts.plugin_context import PluginContext
from elspeth.contracts.secret_scrub import REDACTED_SECRET_TEXT, scrub_payload_for_audit, scrub_transform_error_reason
from elspeth.plugins.infrastructure.clients.fingerprinting import MAX_AUDIT_QUERY_CHARS
from elspeth.plugins.infrastructure.clients.link_header import LINK_PARSE_CAP
from elspeth.plugins.transforms.web_scrape_pagination import PageProvenance, PaginationConfig
from elspeth.testing import make_pipeline_row
from tests.unit.engine.transform_error_audit import persist_transform_error
from tests.unit.plugins.transforms import test_web_scrape_pagination as pagination

context = pagination.context


@pytest.mark.parametrize(("pages", "links"), [(1, 512), (1, 513), (5, 500)], ids=["boundary", "wide", "aggregate"])
@respx.mock
def test_error_writer_preserves_every_page_and_link(context: PluginContext, pages: int, links: int) -> None:
    """Both a single large header and several smaller headers fit the producer limits."""
    mode = "link_header" if pages == 1 else "next_link_css"
    for index in range(1, pages + 1):
        link = ",".join([f"</p{index}>; rel=next"] * links)
        assert len(link) <= LINK_PARSE_CAP
        anchor = f'<a class="next" href="/page-{index + 1}">Next</a>'
        body = anchor * (2 if index == pages else 1)
        respx.get(f"https://{pagination._IP}:443/page-{index}").respond(200, headers={"content-type": "text/html", "link": link}, text=body)
    with closing(pagination._transform(mode)) as transform, patch("socket.getaddrinfo", pagination._dns):
        transform.on_start(context)
        result = transform.process(make_pipeline_row({"url": "https://example.com/page-1"}), context)
    assert result.status == "error" and result.reason is not None
    assert result.reason["code"] == ResponseRefusedReason.NOT_FOLLOWED_MULTIPLE_NEXT_TARGETS
    expected = deepcopy(result.reason["response"]["pagination_pages"])
    assert len(expected) == pages
    for index, page in enumerate(expected, 1):
        assert page["link_evidence"] == [{"value": f"</p{index}>; rel=next"}] * links
    persisted = persist_transform_error(result, plugin_name="web_scrape")
    assert persisted["response"]["pagination_pages"] == expected


def _error_page() -> dict[str, Any]:
    page = PageProvenance(
        number=1,
        request_url="https://example.com/page",
        final_url="https://example.com/page",
        request_ref="request",
        response_ref="response",
        body_bytes=1,
        next_source="link_header",
        stop=ResponseRefusedReason.NOT_RETAINED_CAPABILITY_QUERY,
    ).to_audit()
    page["link_evidence"] = [{"value": "</a>; rel=next"} for _ in range(513)]
    return page


def test_large_page_links_and_other_error_fields_are_scrubbed() -> None:
    page = _error_page()
    sensitive = "ghp_" + "a" * 36
    page["link_evidence"][-2:] = [{"value": sensitive}, {"reason": ResponseRefusedReason.NOT_RETAINED_CAPABILITY_QUERY.value}]
    page["request_ref"] = page["selected_next_url"] = sensitive
    reason: TransformErrorReason = {"reason": "api_error", "error": sensitive, "response": {"pagination_pages": [page]}}
    assert scrub_payload_for_audit(reason)["response"]["pagination_pages"][0]["link_evidence"] == REDACTED_SECRET_TEXT
    scrubbed = scrub_transform_error_reason(reason)
    assert scrubbed["error"] == REDACTED_SECRET_TEXT
    (saved,) = scrubbed["response"]["pagination_pages"]
    assert saved["request_ref"] == saved["selected_next_url"] == REDACTED_SECRET_TEXT
    assert saved["link_evidence"] == [*page["link_evidence"][:-2], {"value": REDACTED_SECRET_TEXT}, page["link_evidence"][-1]]
    assert page["link_evidence"][-2] == {"value": sensitive}


@pytest.mark.parametrize(
    "invalid",
    [
        {"value": {"nested": "text"}},
        {"reason": "unknown"},
        {"value": "text", "extra": "unrecognized"},
        {"value": "x" * (MAX_AUDIT_QUERY_CHARS + 1)},
        None,
    ],
)
def test_malformed_link_keeps_generic_redaction(invalid: object) -> None:
    page = _error_page()
    page["link_evidence"][-1] = invalid
    reason: TransformErrorReason = {"reason": "api_error", "response": {"pagination_pages": [page]}}
    assert scrub_transform_error_reason(reason) == scrub_payload_for_audit(reason)


@pytest.mark.parametrize("invalid", [{"extra": "unrecognized"}, {"number": True}, {"next_source": "unknown"}, {"stop": "unknown"}])
def test_malformed_page_keeps_generic_redaction(invalid: dict[str, object]) -> None:
    page = _error_page() | invalid
    reason: TransformErrorReason = {"reason": "api_error", "response": {"pagination_pages": [page]}}
    assert scrub_transform_error_reason(reason) == scrub_payload_for_audit(reason)


def test_page_budget_matches_pagination_config() -> None:
    limit = PaginationConfig.model_json_schema()["properties"]["max_pages"]["maximum"]
    last = _error_page()
    earlier = last | {"stop": "followed", "link_evidence": [], "selected_next_url": "https://example.com/next"}
    pages = [earlier | {"number": number} for number in range(1, limit)]
    pages.append(last | {"number": limit})
    reason: TransformErrorReason = {"reason": "api_error", "response": {"pagination_pages": pages}}
    assert scrub_transform_error_reason(reason) == reason
    pages.append(last | {"number": limit + 1})
    assert scrub_transform_error_reason(reason) == scrub_payload_for_audit(reason)


def test_link_budget_matches_admission_limits() -> None:
    page = _error_page()
    links = page["link_evidence"]
    # Fill the header to the exact character cap, including commas between entries.
    available = LINK_PARSE_CAP - len(links) + 1
    for index in range(len(links)):
        size = min(MAX_AUDIT_QUERY_CHARS, available - (len(links) - index - 1) * 16)
        links[index] = {"value": f"</{'a' * (size - len('</>; rel=next'))}>; rel=next"}
        available -= size
    assert len(",".join(link["value"] for link in links)) == LINK_PARSE_CAP
    reason: TransformErrorReason = {"reason": "api_error", "response": {"pagination_pages": [page]}}
    assert scrub_transform_error_reason(reason) == reason
    links[-1]["value"] = "</longer>; rel=next"
    assert scrub_transform_error_reason(reason) == scrub_payload_for_audit(reason)
