"""Tests for ASCII-folding of web_scrape wire-visible header fields.

``http.scraping_reason`` and ``http.abuse_contact`` are sent verbatim as the
``X-Scraping-Reason`` / ``X-Abuse-Contact`` request headers, which must be
ASCII-encodable (enforced by ``WebScrapeHTTPConfig``). The LLM composer
can emit typographic punctuation (em/en dashes, curly quotes, ellipses),
so the composer folds those to ASCII as options are finalized \u2014 letting
composer-built pipelines (the first-run tutorial) round-trip. Characters with no
ASCII mapping are left untouched so the config validator still rejects them as a
configuration error for hand-authored / YAML configs that bypass the composer.

These pin the auto-folder composed into ``_options_with_default_llm_reviews``.
"""

from __future__ import annotations

from uuid import uuid4

from elspeth.web.composer.tools._common import _options_with_default_llm_reviews, _prevalidate_plugin_options


def _scrape_options(scraping_reason: str = "Routine fetch", abuse_contact: str = "ops@dta.gov.au") -> dict[str, object]:
    return {
        "url_field": "url",
        "http": {"abuse_contact": abuse_contact, "scraping_reason": scraping_reason},
    }


def test_folds_em_dash_in_scraping_reason() -> None:
    """The exact tutorial failure: an em dash (U+2014) is folded to a hyphen."""
    options = _scrape_options(scraping_reason="Demo pipeline \u2014 fetching own demo pages")
    staged = _options_with_default_llm_reviews(node_id="scrape", plugin="web_scrape", options=options)
    reason = staged["http"]["scraping_reason"]
    assert reason == "Demo pipeline - fetching own demo pages"
    assert reason.isascii()


def test_folds_typographic_punctuation_in_both_header_fields() -> None:
    """En dash, curly quotes, and ellipsis fold to ASCII in both fields."""
    options = _scrape_options(
        scraping_reason="Summarise pages \u2013 \u201cgov\u201d demo\u2026",
        abuse_contact="ops\u2019team@dta.gov.au",
    )
    staged = _options_with_default_llm_reviews(node_id="scrape", plugin="web_scrape", options=options)
    assert staged["http"]["scraping_reason"] == 'Summarise pages - "gov" demo...'
    assert staged["http"]["abuse_contact"] == "ops'team@dta.gov.au"
    assert staged["http"]["scraping_reason"].isascii()
    assert staged["http"]["abuse_contact"].isascii()


def test_noop_for_non_web_scrape_plugin() -> None:
    """A non-scrape plugin's body text (e.g. an LLM prompt) is never folded."""
    options = {"prompt_template": "Write 2\u20134 sentences"}
    staged = _options_with_default_llm_reviews(node_id="t1", plugin="field_mapper", options=options)
    assert staged["prompt_template"] == "Write 2\u20134 sentences"


def test_noop_when_http_block_absent() -> None:
    """web_scrape options without an http block pass through unchanged."""
    options: dict[str, object] = {"url_field": "url"}
    staged = _options_with_default_llm_reviews(node_id="scrape", plugin="web_scrape", options=options)
    assert staged == options


def test_leaves_unmappable_non_ascii_for_the_validator() -> None:
    """Characters with no ASCII mapping are NOT stripped \u2014 the config validator
    must still reject them, so the composer must not silently launder them."""
    options = _scrape_options(scraping_reason="Citizen caf\u00e9 audit \U0001f600")
    staged = _options_with_default_llm_reviews(node_id="scrape", plugin="web_scrape", options=options)
    assert not staged["http"]["scraping_reason"].isascii()


def test_header_refusal_returns_field_error_to_planner() -> None:
    from elspeth.plugins.infrastructure.validation import validate_transform_config

    marker = uuid4().hex
    options = _scrape_options(scraping_reason=marker + "é")
    options.update(schema={"mode": "observed"}, content_field="page_content", fingerprint_field="page_fingerprint")
    message = _prevalidate_plugin_options("transform", "web_scrape", options)
    assert message == (
        "Invalid options for transform 'web_scrape': http.scraping_reason: "
        "Outbound HTTP header value rejected. Use visible ASCII only, no leading or trailing space."
    )
    (error,) = validate_transform_config("web_scrape", options)
    assert error.field == "http.scraping_reason" and error.value is None
    assert marker not in repr((message, error))
    options["http"] = _scrape_options()["http"]
    options["headers"] = {"Accept": marker + "\t"}
    (error,) = validate_transform_config("web_scrape", options)
    assert error.field == "headers" and error.value is None and marker not in repr(error)
