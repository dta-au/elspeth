"""An approved term keeps its review for the original draft or the user's amendment."""

from dataclasses import replace

import pytest

from elspeth.contracts.composer_interpretation import InterpretationKind
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.state import CompositionState
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    PROMPT_TEMPLATE_PARTS_KEY,
    InterpretationReviewIntegrityError,
    approved_prompt_artifact_hash_from_options,
    reconcile_authoritative_reviews,
)
from tests.unit.web.composer.test_authoring_reconciliation import _requirement
from tests.unit.web.composer.test_decision_rows_stay_owed import _node, _rows, _state
from tests.unit.web.composer.test_prompt_patch_reviews import _amended_approved_state, _approved_state
from tests.unit.web.composer.test_tools import _mock_catalog, execute_tool


def _term_state(*, draft: str, accepted: bool) -> CompositionState:
    row = _requirement(
        requirement_id="vague:tone",
        kind=InterpretationKind.VAGUE_TERM,
        user_term="friendly",
        status="resolved" if accepted else "pending",
        draft=draft,
        accepted_value="warm" if accepted else None,
        resolved_prompt_template_hash=stable_hash("warm") if accepted else None,
    )
    options = {
        "prompt_template": "Tone: warm" if accepted else "Tone: pending interpretation",
        PROMPT_TEMPLATE_PARTS_KEY: [
            {"kind": "text", "text": "Tone: "},
            {"kind": "interpretation_ref", "requirement_id": "vague:tone"},
        ],
        INTERPRETATION_REQUIREMENTS_KEY: [row],
        "schema": {"mode": "observed"},
    }
    return _state(_node("model", "llm", options))


def test_accepted_term_with_another_definition_is_open_with_that_definition() -> None:
    proposed = _term_state(draft="formal", accepted=False)
    after = reconcile_authoritative_reviews(_term_state(draft="kind", accepted=True), proposed, turn_start=None)

    [term] = _rows(after, "model")
    assert (term["status"], term["draft"]) == ("pending", "formal")
    assert [term] == _rows(proposed, "model")
    assert after.nodes[0].options["prompt_template"] == "Tone: pending interpretation"


@pytest.mark.parametrize("sent", ["kind", "warm"], ids=["stored_draft", "accepted_value"])
def test_accepted_term_sent_back_in_known_words_stays_accepted(sent: str) -> None:
    previous = _term_state(draft="kind", accepted=True)
    after = reconcile_authoritative_reviews(previous, _term_state(draft=sent, accepted=False), turn_start=None)

    assert _rows(after, "model") == _rows(previous, "model")
    assert after.nodes[0].options["prompt_template"] == "Tone: warm"


@pytest.mark.parametrize("damage", ["hash", "prompt"])
def test_a_new_definition_still_requires_intact_stored_approval(damage: str) -> None:
    previous = _term_state(draft="kind", accepted=True)
    node = previous.nodes[0]
    options = deep_thaw(node.options)
    if damage == "hash":
        options[INTERPRETATION_REQUIREMENTS_KEY][0]["resolved_prompt_template_hash"] = stable_hash("cold")
    else:
        options["prompt_template"] = "Tone: cold"
    damaged = previous.with_node(replace(node, options=options))

    with pytest.raises(InterpretationReviewIntegrityError, match=f"{damage} drifted"):
        reconcile_authoritative_reviews(damaged, _term_state(draft="formal", accepted=False), turn_start=None)


def test_only_the_term_with_a_new_definition_needs_review() -> None:
    previous = _amended_approved_state()
    catalog = _mock_catalog()
    exported = execute_tool("get_pipeline_state", {"component": "set_pipeline_arguments"}, previous, catalog)
    assert exported.success
    arguments = deep_thaw(exported.data)
    options = arguments["nodes"][0]["options"]
    category = next(row for row in options[INTERPRETATION_REQUIREMENTS_KEY] if row["user_term"] == "category")
    category["draft"] = "billing categories"

    result = execute_tool("set_pipeline", arguments, previous, catalog)

    assert result.success, result.validation.errors
    before = {row["id"]: row for row in _rows(previous, "code_themes")}
    after = {row["id"]: row for row in _rows(result.updated_state, "code_themes")}
    assert (after["category"]["status"], after["category"]["draft"]) == ("pending", "billing categories")
    assert after == {**before, "category": after["category"]}
    updated = result.updated_state.nodes[0].options
    assert updated["prompt_template"] == "Classify pending interpretation for {{ row.text }}. Audience: new users"
    assert updated["approved_prompt_artifact_hash"] == approved_prompt_artifact_hash_from_options(updated)
    assert updated["approved_prompt_artifact_hash"] != previous.nodes[0].options["approved_prompt_artifact_hash"]


def test_new_wording_and_new_definition_both_need_review() -> None:
    previous = _approved_state(structured=True)
    parts = deep_thaw(previous.nodes[0].options[PROMPT_TEMPLATE_PARTS_KEY])
    parts[0]["text"] = "Identify "
    patch = {
        PROMPT_TEMPLATE_PARTS_KEY: parts,
        INTERPRETATION_REQUIREMENTS_KEY: [{"kind": "vague_term", "user_term": "category", "draft": "billing categories"}],
    }

    result = execute_tool("patch_node_options", {"node_id": "code_themes", "patch": patch}, previous, _mock_catalog())

    assert result.success, result.validation.errors
    pending = {row["kind"]: row for row in _rows(result.updated_state, "code_themes") if row["status"] == "pending"}
    assert set(pending) == {"vague_term", "llm_prompt_template"}
    assert pending["vague_term"]["draft"] == "billing categories"
    assert result.updated_state.nodes[0].options["prompt_template"] == "Identify pending interpretation for {{ row.text }}."


@pytest.mark.parametrize("spaces", ["", " "])
def test_only_an_exact_amendment_survives_a_wording_edit(spaces: str) -> None:
    previous = _amended_approved_state()
    category = next(row for row in _rows(previous, "code_themes") if row["id"] == "category")
    assert (category["draft"], category["accepted_value"]) == ("old rejected broad categories", "support categories")
    parts = deep_thaw(previous.nodes[0].options[PROMPT_TEMPLATE_PARTS_KEY])
    parts[0]["text"] = "Identify "
    patch = {
        PROMPT_TEMPLATE_PARTS_KEY: parts,
        INTERPRETATION_REQUIREMENTS_KEY: [
            {"kind": "vague_term", "user_term": "category", "draft": "support categories" + spaces},
            {"kind": "vague_term", "user_term": "audience", "draft": "everyone"},
        ],
    }

    result = execute_tool("patch_node_options", {"node_id": "code_themes", "patch": patch}, previous, _mock_catalog())

    assert result.success, result.validation.errors
    pending = [row for row in _rows(result.updated_state, "code_themes") if row["status"] == "pending"]
    if not spaces:
        assert [row["kind"] for row in pending] == ["llm_prompt_template"]
        assert next(row for row in _rows(result.updated_state, "code_themes") if row["id"] == "category") == category
        assert (
            result.updated_state.nodes[0].options["prompt_template"]
            == "Identify support categories for {{ row.text }}. Audience: new users"
        )
        return
    assert sorted(row["kind"] for row in pending) == ["llm_prompt_template", "vague_term"]
    [term] = [row for row in pending if row["kind"] == "vague_term"]
    assert (term["id"], term["draft"], term["event_id"]) == ("category", "support categories ", None)
    assert (
        result.updated_state.nodes[0].options["prompt_template"]
        == "Identify pending interpretation for {{ row.text }}. Audience: new users"
    )
