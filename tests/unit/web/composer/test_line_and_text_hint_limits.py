"""line_explode and text-sink assistance: facts where unasked, typical compositions with their limits where asked.

The issue-code ``summary`` is attached to a validation entry without the planner
asking, so it states facts only. A typical composition may be taught where the
planner asks (the plugin card and ``suggested_fixes``), and then it says it is
typical, when it applies and that it is not a required placement. Each claim
those texts make is checked against the semantic validator below, so a hint
that stops being true fails here.
"""

from __future__ import annotations

import re

from elspeth.contracts.plugin_semantics import SemanticOutcome
from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.plugins.sinks.text_sink import TextSink
from elspeth.plugins.transforms.line_explode import LineExplode
from elspeth.web.composer._semantic_validator import validate_semantic_contracts
from tests.unit.web.composer import test_semantic_validator as validator_cases
from tests.unit.web.composer.test_semantic_validator import _llm_node, _one_sink_edge, _sink_state, _web_scrape_node

_LINE_CODE = "line_explode.source_field.line_framed_text"
_TEXT_CODE = "text.field.single_line_text"
_LIMIT = re.compile(r"\bnot a required placement\b", re.IGNORECASE)


def _plugin_pair_pattern() -> re.Pattern[str]:
    manager = get_shared_plugin_manager()
    names = {plugin.name for plugin in (*manager.get_sources(), *manager.get_transforms(), *manager.get_sinks())}
    alternation = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<![\w-])(?:{alternation})\s*(?:->|→)\s*(?:{alternation})(?![\w-])")


def _asked_texts() -> list[str]:
    texts: list[str] = []
    for plugin, code in ((LineExplode, _LINE_CODE), (TextSink, _TEXT_CODE)):
        card = plugin.get_agent_assistance(issue_code=None)
        issue = plugin.get_agent_assistance(issue_code=code)
        assert card is not None and issue is not None
        texts.extend(card.composer_hints)
        texts.extend(issue.suggested_fixes)
    return texts


def test_pair_pattern_control() -> None:
    pair = _plugin_pair_pattern()
    assert pair.search("llm -> line_explode -> text")
    assert not pair.search("source_field -> output_field")


def test_unasked_summaries_state_facts_only() -> None:
    pair = _plugin_pair_pattern()
    placement = re.compile(r"\b(?:put|insert|between|instead|in front|before this sink|remed(?:y|ies))\b", re.IGNORECASE)
    for plugin, code in ((LineExplode, _LINE_CODE), (TextSink, _TEXT_CODE)):
        assistance = plugin.get_agent_assistance(issue_code=code)
        assert assistance is not None
        assert not pair.search(assistance.summary), assistance.summary
        assert not placement.search(assistance.summary), assistance.summary
    text_summary = TextSink.get_agent_assistance(issue_code=_TEXT_CODE)
    assert text_summary is not None
    assert "line_explode" not in text_summary.summary
    assert "document" not in text_summary.summary


def test_asked_compositions_state_their_limits() -> None:
    pair = _plugin_pair_pattern()
    compositions = [text for text in _asked_texts() if pair.search(text) or text.lower().startswith("typical")]
    compositions += [text for text in _asked_texts() if "line_explode in front" in text or "line_explode before" in text]
    assert len(set(compositions)) >= 4, compositions
    for text in set(compositions):
        assert re.search(r"\btypical\b", text, re.IGNORECASE), text
        assert _LIMIT.search(text), text


def test_typical_composition_authors_clean() -> None:
    """llm -> line_explode -> text with the sink's field set to output_field validates."""
    state = validator_cases.TestSinkSemanticAcceptanceCriteria()._llm_through_line_explode_state(sink_field="line")
    errors, warnings, contracts = validate_semantic_contracts(state)
    assert errors == () and warnings == ()
    assert _one_sink_edge(contracts).outcome is SemanticOutcome.SATISFIED


def test_not_a_required_placement_single_line_values_need_no_line_explode() -> None:
    """The text sink needs single-line values; a compact producer satisfies it without line_explode."""
    state = _sink_state(
        producer=_web_scrape_node(scrape_format="text", text_separator=" "),
        sink_plugin="text",
        sink_field="content",
    )
    errors, _warnings, contracts = validate_semantic_contracts(state)
    assert errors == ()
    assert _one_sink_edge(contracts).outcome is SemanticOutcome.SATISFIED


def test_the_requirement_is_real_multiline_values_conflict_with_the_text_sink() -> None:
    state = _sink_state(producer=_llm_node(), sink_plugin="text", sink_field="announcement")
    errors, _warnings, contracts = validate_semantic_contracts(state)
    edge = _one_sink_edge(contracts)
    assert edge.outcome is SemanticOutcome.CONFLICT
    assert edge.requirement.requirement_code == _TEXT_CODE
    assert len(errors) == 1


def test_document_sink_takes_a_whole_multiline_value() -> None:
    state = _sink_state(producer=_llm_node(), sink_plugin="document", sink_field="announcement")
    errors, _warnings, contracts = validate_semantic_contracts(state)
    assert errors == ()
    assert _one_sink_edge(contracts).outcome is SemanticOutcome.SATISFIED
