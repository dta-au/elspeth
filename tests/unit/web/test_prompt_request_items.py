"""The options that the prompt review covers beside the prompt texts."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest

from elspeth.contracts.hashing import stable_hash
from elspeth.web.interpretation_state import (
    PROMPT_SURFACE_REVIEW_MAX_CHARS,
    prompt_request_items_from_options,
    prompt_review_anchor_hash_from_options,
    prompt_review_draft_from_options,
)

BLOB = str(UUID(int=7))
SHA = "a" * 64
FILE = {"blob_ref": BLOB, "mode": "inline_content", "sha256": SHA}


def _lines(**options: Any) -> list[str]:
    return [item.line for item in prompt_request_items_from_options({"prompt_template": "Rate {{ row.text }}.", **options})]


@pytest.mark.parametrize(
    ("options", "lines"),
    [
        ({"lookup": {"rates": "low", "file": FILE}}, [f'Lookup data the prompt can use: "rates" = "low", "file" = file {BLOB}, SHA-256 {SHA} (contents not shown).']),
        ({"lookup": FILE}, [f"Lookup data the prompt can use: file {BLOB}, SHA-256 {SHA} (contents not shown)."]),
        ({"image_inputs": [{"field": "a", "format_field": "kind", "required": False}]}, ['Images sent with the prompt: "a" (type from field "kind", left out when the row has none).']),
        ({"image_inputs": "photo"}, ["Images sent with the prompt: (an entry that plugin validation rejects)."]),
        ({"lookup": None, "image_inputs": [], "required_input_fields": ["text", "note"]}, []),
        ({"required_input_fields": []}, []),
        ({"output_fields": [{"suffix": "score", "type": "integer"}]}, ['Answer fields the model is asked for: "score" (integer).', "Answer format: standard JSON."]),
        ({"output_fields": [{"suffix": "tone", "type": "enum", "values": ["low", "high"], "nullable": True}], "response_format": "structured"}, ['Answer fields the model is asked for: "tone" (one of "low", "high", or null).', "Answer format: enforced by the provider."]),
        ({"output_fields": [{"suffix": "tone", "type": "enum", "values": list("abcdefg")}]}, ['Answer fields the model is asked for: "tone" (one of "a", "b", "c", "d", "e" and 2 more).', "Answer format: standard JSON."]),
        ({"output_fields": "score", "response_format": 1}, ["Answer fields the model is asked for: (an entry that plugin validation rejects).", "Answer format: (a value that plugin validation rejects)."]),
        ({"response_format": "structured"}, []),
        ({"prompt_template": "{{ row | tojson }}", "required_input_fields": []}, ["The prompt can read every field of the row."]),
        ({"prompt_template": "{{ row | tojson }}{{ row.text }}", "required_input_fields": ["text", "note"]}, ['Row fields the prompt can read beside those it names: "note".']),
        ({"prompt_template": FILE, "required_input_fields": ["text"]}, ['Row fields the prompt can read: "text".']),
    ],
)  # fmt: skip
def test_each_option_is_named_as_what_it_sends(options: dict[str, Any], lines: list[str]) -> None:
    assert _lines(**options) == lines


@pytest.mark.parametrize(
    "pair",
    [
        ({"a": 1}, {"a": 1.0}),
        ({"a": {"x": 1, "y": 2}}, {"a": {"y": 2, "x": 1}}),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
    ],
)
def test_lookup_review_follows_rendered_values(pair: tuple[dict[str, Any], dict[str, Any]]) -> None:
    before, after = [{"prompt_template": "{{ lookup }}", "lookup": value} for value in pair]
    assert prompt_review_draft_from_options(before) != prompt_review_draft_from_options(after)
    assert prompt_review_anchor_hash_from_options(before) != prompt_review_anchor_hash_from_options(after)


def test_query_variables_keep_their_declared_order_in_text_and_review() -> None:
    before, after = [
        {"queries": {"q": {"input_fields": fields, "template": "{{ row }}"}}}
        for fields in ({"a": "first", "b": "second"}, {"b": "second", "a": "first"})
    ]
    assert prompt_review_anchor_hash_from_options(before) != prompt_review_anchor_hash_from_options(after)
    draft = prompt_review_draft_from_options(after)
    assert draft and draft.index("row.b") < draft.index("row.a")


def test_lookup_line_shows_short_values_and_identifies_omitted_contents() -> None:
    [line] = _lines(lookup={"a": "low", "b": "top", "long": "z" * 10000})
    assert '"a" = "low", "b" = "top", "long" = 10000 characters (contents not shown)' in line
    [many] = _lines(lookup={str(index): "x" * 70 for index in range(100)})
    assert len(many) <= 1000
    assert "more not listed" in many


def test_a_query_that_hands_on_the_source_row_names_the_fields_it_can_read() -> None:
    query = {"name": "q", "input_fields": {"text": "text"}, "template": "{{ row.source_row | tojson }}"}
    [item] = prompt_request_items_from_options({"queries": [query], "required_input_fields": ["text", "note"]})
    assert item.line == 'Row fields the prompt can read beside those it names: "note".'
    named = {**query, "template": "{{ row.text }}{{ row.source_row['note'] }}"}
    assert prompt_request_items_from_options({"queries": [named], "required_input_fields": ["text", "note", "more"]}) == ()


def test_a_query_that_gets_the_source_row_covers_newly_declared_fields() -> None:
    query = {"name": "q", "input_fields": {"text": "text"}, "template": "{{ row.text }} {{ row.get('source_row') | tojson }}"}
    before = {"queries": [query], "required_input_fields": ["text"]}
    after = {**before, "required_input_fields": ["text", "note"]}

    [item] = prompt_request_items_from_options(after)
    assert item.line == 'Row fields the prompt can read beside those it names: "note".'
    assert prompt_review_anchor_hash_from_options(before) != prompt_review_anchor_hash_from_options(after)
    named = {**query, "template": "{{ row.get('text') }} {{ row.source_row.get('text') }}"}
    assert prompt_request_items_from_options({**after, "queries": [named]}) == ()


def test_each_query_states_its_own_answer_fields_and_format() -> None:
    tone = {"name": "tone", "input_fields": {}, "template": "A", "output_fields": [{"suffix": "score", "type": "integer"}]}
    style = {**tone, "name": "style", "response_format": "structured"}
    free = {"name": "free", "input_fields": {}, "template": "B"}
    assert [item.line for item in prompt_request_items_from_options({"queries": [tone, style, free]})] == [
        'Answer fields the model is asked for: "tone": "score" (integer), "style": "score" (integer).',
        'Answer format: "tone": standard JSON, "style": enforced by the provider.',
    ]


def test_a_changed_prompt_is_judged_by_its_own_text() -> None:
    named: dict[str, Any] = {"prompt_template": "Rate {{ row.text }}.", "required_input_fields": ["text", "note"]}
    whole = {**named, "prompt_template": "Rate {{ row | tojson }}."}
    assert [_lines(**options) for options in (named, whole, named, whole)] == [
        [],
        ['Row fields the prompt can read beside those it names: "note", "text".'],
    ] * 2


def test_a_step_without_a_prompt_or_without_such_options_keeps_its_anchor() -> None:
    assert prompt_request_items_from_options({"lookup": {"a": "b"}}) == ()
    plain = {"prompt_template": "Rate {{ row.text }}.", "required_input_fields": ["text"]}
    assert prompt_review_anchor_hash_from_options(plain) is None
    assert prompt_review_draft_from_options(plain) == "Rate {{ row.text }}."


@pytest.mark.parametrize("system", [{}, {"system_prompt": "Be brief."}])
def test_every_item_is_in_the_anchor_and_in_the_draft(system: dict[str, Any]) -> None:
    base = {"prompt_template": "Rate {{ row | tojson }}.", "required_input_fields": ["text"], **system}
    values = [base, {**base, "required_input_fields": ["note"]}]
    values += [{**base, "lookup": {"a": value}} for value in ("x", "y")]
    values += [{**base, "image_inputs": [{"field": field, "format": "png"}]} for field in ("p", "q")]
    values += [{**base, "output_fields": [{"suffix": "score", "type": kind}]} for kind in ("integer", "number")]
    values.append({**values[-1], "response_format": "structured"})
    assert len({prompt_review_anchor_hash_from_options(options) for options in values}) == len(values)
    for options in values:
        draft = prompt_review_draft_from_options(options)
        assert draft is not None
        assert all(item.line in draft for item in prompt_request_items_from_options(options))


def test_a_draft_stays_within_its_bound_and_keeps_the_items() -> None:
    lookup = {f"name-{number}": "x" for number in range(2000)}
    options = {
        "prompt_template": "Rate {{ row | tojson }}. " * 1000,
        "lookup": lookup,
        "image_inputs": [{"field": f"{number}" * 100, "format": "png"} for number in range(20)],
        "required_input_fields": [f"field_{number}" * 10 for number in range(200)],
        "output_fields": [
            {"suffix": f"s{number}" * 50, "type": "enum", "values": [f"{value}" * 300 for value in range(9)]} for number in range(20)
        ],
        "response_format": "structured",
    }
    draft = prompt_review_draft_from_options(options)
    assert draft is not None
    assert len(draft) <= PROMPT_SURFACE_REVIEW_MAX_CHARS
    assert "more not listed; the review attests all of them." in draft


def test_a_resolved_term_leaves_the_items_as_they_are() -> None:
    parts = [
        {"kind": "text", "text": "Rate how "},
        {"kind": "interpretation_ref", "requirement_id": "cool"},
        {"kind": "text", "text": " {{ row | tojson }} is."},
    ]
    requirement = {
        "id": "cool",
        "kind": "vague_term",
        "user_term": "cool",
        "status": "resolved",
        "draft": "new",
        "event_id": "event-1",
        "accepted_value": "new {{ row.other }}",
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": stable_hash("new {{ row.other }}"),
    }
    options = {
        "prompt_template_parts": parts,
        "interpretation_requirements": [requirement],
        "required_input_fields": ["other", "text"],
    }
    before = prompt_request_items_from_options({**options, "prompt_template": "Rate how pending interpretation {{ row | tojson }} is."})
    after = prompt_request_items_from_options({**options, "prompt_template": "Rate how new {{ row.other }} {{ row | tojson }} is."})
    assert before == after != ()
