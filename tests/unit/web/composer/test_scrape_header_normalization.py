"""Composer accepts scrape headers verbatim or returns actionable advice."""

from __future__ import annotations

from copy import deepcopy
from uuid import uuid4

import pytest
import yaml

from elspeth.web.composer.tools._common import _options_with_default_llm_reviews, _prevalidate_plugin_options, scrape_header_refusal
from elspeth.web.composer.yaml_importer import RuntimeYamlImportError, composition_state_from_runtime_yaml
from tests.unit.web.composer.test_splice_transform_tool import _arguments, _state
from tests.unit.web.composer.test_tools import _empty_state, _mock_catalog, _valid_pipeline_args, execute_tool


def _scrape_options(scraping_reason: str = "Routine fetch", abuse_contact: str = "ops@dta.gov.au") -> dict[str, object]:
    return {
        "url_field": "url",
        "http": {"abuse_contact": abuse_contact, "scraping_reason": scraping_reason},
    }


def test_review_staging_preserves_both_headers() -> None:
    options = _scrape_options(
        scraping_reason="Summarise pages \u2013 \u201cgov\u201d demo\u2026",
        abuse_contact="ops\u2019team@dta.gov.au",
    )
    staged = _options_with_default_llm_reviews(node_id="scrape", plugin="web_scrape", options=options)
    assert staged["http"]["scraping_reason"] == "Summarise pages \u2013 \u201cgov\u201d demo\u2026"
    assert staged["http"]["abuse_contact"] == "ops\u2019team@dta.gov.au"


@pytest.mark.parametrize("tool", ["set_pipeline", "upsert_node", "splice_transform", "patch_node_options", "import"])
def test_refuse_then_repeat_with_the_suggested_characters(tool: str) -> None:
    """A blanket hyphen suggestion loses the plain letters in the reason and contact on every staging path."""
    catalog = _mock_catalog()
    state = _empty_state()
    pipeline = _valid_pipeline_args()
    node = pipeline["nodes"][0]
    options = _scrape_options()
    options.update(schema={"mode": "observed"}, content_field="page_content", fingerprint_field="page_fingerprint")
    node.update(plugin="web_scrape", options=options)
    step = node["id"]
    if tool == "set_pipeline":
        args = pipeline
    elif tool == "splice_transform":
        state = _state()
        args = _arguments(options=options)
        args["node"]["plugin"] = "web_scrape"
        step = "inserted"
    elif tool == "patch_node_options":
        seed = execute_tool("set_pipeline", deepcopy(pipeline), state, catalog)
        assert seed.success, seed.validation.errors
        state = seed.updated_state
        args = {"node_id": step, "patch": {"http": options["http"]}}
    else:
        args = node
    http = options["http"]
    http.update(scraping_reason="Demo\t—\u2003“pages”… café", abuse_contact="ops\u2019straße\u200b@dta.gov.au")
    original = deepcopy(args)

    def imported():
        return composition_state_from_runtime_yaml(
            yaml.safe_dump(
                {
                    "sources": {"source": pipeline["source"]},
                    "transforms": [
                        {
                            "name": step,
                            "plugin": "web_scrape",
                            "input": "source_out",
                            "on_success": "main",
                            "on_error": "discard",
                            "options": options,
                        }
                    ],
                }
            )
        )

    if tool == "import":
        with pytest.raises(RuntimeYamlImportError) as exc:
            imported()
        message = str(exc.value)
    else:
        refused = execute_tool(tool, args, state, catalog)
        assert not refused.success
        assert refused.updated_state is state
        message = refused.validation.errors[0].message
    assert args == original
    assert f"Step {step}" in message
    assert "http.scraping_reason" in message and "http.abuse_contact" in message
    assert "ops" not in message and "Demo" not in message
    for field, replacements in (
        ("scraping_reason", [("—", "-"), ("“", '"'), ("”", '"'), ("…", "..."), ("é", "e"), ("\t", " "), ("\u2003", " ")]),
        ("abuse_contact", [("\u2019", "'"), ("ß", "ss"), ("\u200b", "")]),
    ):
        for bad, plain in replacements:
            assert f"U+{ord(bad):04X} with {plain!r}" in message
            http[field] = http[field].replace(bad, plain)
    if tool == "import":
        saved = imported()
    else:
        retried = execute_tool(tool, args, state, catalog)
        assert retried.success, retried.validation.errors
        saved = retried.updated_state
    actual = next(n for n in saved.nodes if n.id == step)
    assert actual.options["http"] == http
    assert http["abuse_contact"] == "ops'strasse@dta.gov.au"
    if tool == "splice_transform":
        refused = execute_tool(tool, original, saved, catalog)
        assert not refused.success and refused.updated_state is saved
        assert refused.validation.errors[0].message == message
        replay = execute_tool(tool, args, saved, catalog)
        assert replay.success and replay.updated_state is saved
        assert replay.data["already_applied"] is True


def test_each_distinct_header_character_has_advice_even_after_twelve() -> None:
    """Stopping at twelve omits the final letters, including the ligature and sharp s."""
    bad = "áàäâãåçíïéèöüñßØœŁƀ🙂"
    plain = [*"aaaaaaciieeoun", "ss", "O", "oe", "L", "b", "-"]
    message = scrape_header_refusal("fetch", "web_scrape", _scrape_options(bad * 2))
    assert message is not None
    for char, replacement in zip(bad, plain, strict=True):
        assert message.count(f"U+{ord(char):04X} with {replacement!r}") == 1


def test_long_header_advice_survives_yaml_error_limit() -> None:
    """A truncated list or a hyphen catch-all gives the wrong remedy for letters late in a long input."""
    bad = "".join(chr(code) for code in range(192, 512)) + "ß"
    message = scrape_header_refusal("fetch", "web_scrape", _scrape_options(bad, bad))
    assert message is not None
    assert str(RuntimeYamlImportError(message)) == message
    assert "Step fetch" in message and "http.scraping_reason" in message and "http.abuse_contact" in message
    assert "plain letters" in message and "U+00DF with 'ss'" in message
    assert "Remove format characters" in message and "Replace tabs and other whitespace with plain spaces" in message
    assert "remaining non-ASCII or control characters" in message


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
