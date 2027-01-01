"""What goes to the model beside the prompt text puts the prompt before the user again."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tests.unit.web.composer.test_prompt_patch_reviews import _approved_state
from tests.unit.web.sessions.routes.composer.test_explicit_approve_accept_review_cards import NODE, PROMPT_SITE, Seed, _harness
from tests.unit.web.sessions.routes.composer.test_prompt_review_covers_query_fields import (
    FIRST,
    QUERIES,
    SECOND,
    _approve,
    _edit,
    _prompt_cards,
    _run_is_open,
    _with_declared_fields,
)
from tests.unit.web.sessions.routes.composer.test_term_cards_and_proposal_lines import _accept_shield_review

from elspeth.contracts.freeze import deep_thaw
from elspeth.web.composer.state import CompositionState
from elspeth.web.interpretation_state import (
    approved_prompt_artifact_hash_from_options,
    open_unfit_reviews,
    prompt_review_anchor_hash_from_options,
    prompt_review_draft_from_options,
)

WHOLE_ROW = "Is this clear? {{ row | tojson }}"
NAMED_FIELD = "Is this clear? {{ row.text }}"


def _approved(**changes: Any) -> Seed:
    """The seed step with ``changes`` in its options and its prompt approved as it then stands."""

    def seed(state: CompositionState) -> CompositionState:
        state = _with_declared_fields(state)
        node = state.nodes[0]
        options = {**deep_thaw(node.options), "required_input_fields": ["text"], **changes}
        review = next(row for row in options["interpretation_requirements"] if row["kind"] == "llm_prompt_template")
        review["draft"] = review["accepted_value"] = prompt_review_draft_from_options(options)
        review["resolved_prompt_template_hash"] = prompt_review_anchor_hash_from_options(options)
        options["approved_prompt_artifact_hash"] = approved_prompt_artifact_hash_from_options(options)
        return state.with_node(replace(node, options=options))

    return seed


ONE_PROMPT = {"prompt_template": NAMED_FIELD}
SEVERAL_QUERIES = QUERIES


@pytest.mark.parametrize("prompt", [ONE_PROMPT, SEVERAL_QUERIES], ids=["one-prompt", "several-queries"])
@pytest.mark.parametrize(
    ("patch", "line"),
    [
        ({"lookup": {"rates": {"low": 1}}}, 'Lookup data the prompt can use: "rates" = {"low": 1}.'),
        ({"image_inputs": [{"field": "photo", "format": "png"}]}, 'Images sent with the prompt: "photo" (png).'),
    ],
    ids=["lookup", "image_inputs"],
)
@pytest.mark.asyncio
async def test_what_is_sent_beside_the_text_opens_the_prompt_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt: dict[str, Any], patch: dict[str, Any], line: str
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_approved(**prompt))
    assert await _run_is_open(harness)

    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": patch}, "edit-1")

    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _prompt_cards(harness)
    assert card.llm_draft.endswith(f"\n\nBeside the prompt text:\n{line}")
    assert not await _run_is_open(harness)
    shown = await _approve(harness, card)
    assert [entry["line"] for entry in shown["authored_surface"]["prompt_request"]] == [line]
    assert await _run_is_open(harness)


@pytest.mark.parametrize(
    ("before", "after", "display"),
    [
        ("low", "top", '"top"'),
        (1, 1.0, "1.0"),
        ({"low": 1, "top": 2}, {"top": 2, "low": 1}, '{"top": 2, "low": 1}'),
    ],
)
@pytest.mark.asyncio
async def test_other_lookup_data_under_the_same_name_opens_the_prompt_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: object, after: object, display: str
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_approved(**ONE_PROMPT, lookup={"rate": before}))
    assert await _run_is_open(harness)

    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": {"lookup": {"rate": after}}}, "edit-1")

    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _prompt_cards(harness)
    assert not await _run_is_open(harness)
    shown = await _approve(harness, card)
    [lookup] = shown["authored_surface"]["prompt_request"]
    assert lookup["line"] == f'Lookup data the prompt can use: "rate" = {display}.'
    assert lookup["line"] in card.llm_draft
    assert await _run_is_open(harness)


@pytest.mark.asyncio
async def test_another_readable_field_of_a_whole_row_opens_the_prompt_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_approved(prompt_template=WHOLE_ROW))

    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": {"required_input_fields": ["note", "text"]}}, "edit-1")

    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _prompt_cards(harness)
    assert 'Row fields the prompt can read beside those it names: "note", "text".' in card.llm_draft
    assert not await _run_is_open(harness)
    await _approve(harness, card)
    assert await _run_is_open(harness)


SCORE = {"suffix": "score", "type": "integer"}


@pytest.mark.asyncio
async def test_ordered_card_names_the_query_supplying_the_same_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def queries(first: str, second: str) -> list[dict[str, Any]]:
        return [
            {**FIRST, "output_fields": [SCORE], "structured_output_prefix": first},
            {**SECOND, "output_fields": [SCORE], "structured_output_prefix": second},
            {"name": "third", "input_fields": {"score": "result_score"}, "template": "Explain {{ row.score }}"},
        ]

    before = {**QUERIES, "queries": queries("result", "other"), "query_input_mode": "ordered", "pool_size": 1}
    after = queries("other", "result")
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_approved(**before))
    assert await _run_is_open(harness)
    assert 'Query "third" reads "result_score" from query "first"' in str(prompt_review_draft_from_options(before))
    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": {"queries": after}}, "edit-1")

    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _prompt_cards(harness)
    assert not await _run_is_open(harness)
    line = 'Query "third" reads "result_score" from query "second"'
    assert line in card.llm_draft
    shown = await _approve(harness, card)
    assert any(line in item["line"] for item in shown["authored_surface"]["prompt_request"])
    assert await _run_is_open(harness)


@pytest.mark.parametrize("mode", ["ordered", "upstream"])
def test_only_ordered_queries_read_an_earlier_response(mode: str) -> None:
    consumer = {**SECOND, "input_fields": {"text": "first_answer"}}
    base = {"queries": [FIRST, consumer], "response_field": "answer", "query_input_mode": mode}
    changed = {**base, "response_field": "reply"}
    assert (prompt_review_anchor_hash_from_options(base) != prompt_review_anchor_hash_from_options(changed)) is (mode == "ordered")
    line = 'Query "second" reads "first_answer" from query "first"'
    assert (line in str(prompt_review_draft_from_options(base))) is (mode == "ordered")
    assert line not in str(prompt_review_draft_from_options(changed))


@pytest.mark.parametrize(
    ("before", "patch", "line"),
    [
        (ONE_PROMPT, {"output_fields": [SCORE]}, 'Answer fields the model is asked for: "score" (integer).'),
        (
            {**ONE_PROMPT, "output_fields": [SCORE]},
            {"output_fields": [{**SCORE, "type": "number"}]},
            'Answer fields the model is asked for: "score" (number).',
        ),
        ({**ONE_PROMPT, "output_fields": [SCORE]}, {"response_format": "structured"}, "Answer format: enforced by the provider."),
        (
            SEVERAL_QUERIES,
            {"queries": [{**FIRST, "output_fields": [SCORE]}, SECOND]},
            'Answer fields the model is asked for: "first": "score" (integer).',
        ),
        (
            {**QUERIES, "queries": [{**FIRST, "output_fields": [SCORE]}, SECOND]},
            {"queries": [{**FIRST, "output_fields": [SCORE], "response_format": "structured"}, SECOND]},
            'Answer format: "first": enforced by the provider.',
        ),
    ],
    ids=["fields", "field-type", "format", "query-fields", "query-format"],
)
@pytest.mark.asyncio
async def test_another_form_of_the_answer_opens_the_prompt_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: dict[str, Any], patch: dict[str, Any], line: str
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_approved(**before))
    assert await _run_is_open(harness)

    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": patch}, "edit-1")

    await _accept_shield_review(harness, PROMPT_SITE)
    [card] = await _prompt_cards(harness)
    assert line in card.llm_draft.splitlines()
    if line.startswith("Answer fields"):
        assert "standard JSON" in card.llm_draft
    assert not await _run_is_open(harness)
    await _approve(harness, card)
    assert await _run_is_open(harness)


@pytest.mark.parametrize("patch", [{"required_input_fields": ["note", "text"]}, {"temperature": 0.5}, {"lookup": {}}])
@pytest.mark.asyncio
async def test_a_setting_that_sends_nothing_else_opens_no_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patch: dict[str, Any]
) -> None:
    harness = await _harness(tmp_path, monkeypatch, "auto_commit", seed=_approved(**ONE_PROMPT))

    await _edit(harness, "patch_node_options", {"node_id": NODE, "patch": patch}, "edit-1")

    await _accept_shield_review(harness)
    assert await _prompt_cards(harness) == []
    assert await _run_is_open(harness)


def test_a_file_beneath_lookup_reopens_the_copied_prompt_review() -> None:
    """The copy of a session holds its own files, so an approval that names the first session's file is not about them."""

    def marker() -> dict[str, str]:
        return {"blob_ref": str(uuid4()), "mode": "inline_content", "sha256": "a" * 64}

    def statuses(state: CompositionState) -> list[str]:
        rows = open_unfit_reviews(state).nodes[0].options["interpretation_requirements"]
        return [row["status"] for row in rows if row["kind"] == "llm_prompt_template"]

    approved = _approved(**ONE_PROMPT, lookup={"rates": {"low": marker()}})(_approved_state())
    assert statuses(approved) == ["resolved"]
    node = approved.nodes[0]
    copied = approved.with_node(replace(node, options={**node.options, "lookup": {"rates": {"low": marker()}}}))
    assert statuses(copied) == ["pending"]
