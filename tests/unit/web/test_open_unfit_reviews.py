"""Which approvals count as not given, and what a write does with them."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.hashing import stable_hash
from elspeth.web.composer.state import CompositionState
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import (
    GATE_CONDITION_AUTHORED_USER_TERM,
    INTERPRETATION_REQUIREMENTS_KEY,
    NO_LLM_TEXT_DRAFT,
    PROMPT_SHIELD_USER_TERM,
    RAW_HTML_CLEANUP_USER_TERM,
    WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
    InterpretationReviewIntegrityError,
    InterpretationReviewPending,
    approved_prompt_artifact_hash_from_options,
    interpretation_sites,
    materialize_state_for_execution,
    open_unfit_reviews,
    pipeline_decision_facts,
    prompt_review_draft_from_options,
    reconcile_authoritative_reviews,
)
from tests.unit.web.composer.test_decision_rows_stay_owed import (
    IDENTITY,
    LOWER,
    OTHER_IDENTITY,
    _decided,
    _gate,
    _node,
    _owed,
    _rows,
    _scrape_options,
    _shielded,
    _unshielded,
)
from tests.unit.web.composer.test_decision_rows_stay_owed import (
    _state as _steps,
)
from tests.unit.web.composer.test_prompt_patch_reviews import _approved_state
from tests.unit.web.composer.test_tools import _mock_catalog, execute_tool

NODE = "code_themes"
OTHER_MODEL = "openai/gpt-4o-mini"
APPROVED_MODEL = "openai/gpt-4o"
APPROVED_SYSTEM = "Classify the row using the requested categories."
SOURCE_EDIT = {"patch": {"delimiter": ";"}}


def _with(state: CompositionState, **changes: Any) -> CompositionState:
    node = state.nodes[0]
    return state.with_node(replace(node, options={**deep_thaw(node.options), **changes}))


def _with_stored_digest(state: CompositionState) -> CompositionState:
    """The digest of the whole prompt as the server stores it with every version it writes."""
    return _with(state, approved_prompt_artifact_hash=approved_prompt_artifact_hash_from_options(state.nodes[0].options))


def _row(state: CompositionState, kind: str) -> dict[str, Any]:
    return next(row for row in deep_thaw(state.nodes[0].options)[INTERPRETATION_REQUIREMENTS_KEY] if row["kind"] == kind)


def _with_row(state: CompositionState, kind: str, **changes: Any) -> CompositionState:
    rows = deep_thaw(state.nodes[0].options)[INTERPRETATION_REQUIREMENTS_KEY]
    return _with(state, **{INTERPRETATION_REQUIREMENTS_KEY: [{**row, **changes} if row["kind"] == kind else row for row in rows]})


def test_a_draft_whose_approvals_fit_is_the_same_object() -> None:
    state = _approved_state()
    assert open_unfit_reviews(state) is state
    assert interpretation_sites(state) == ()


@pytest.mark.parametrize(
    ("changes", "kind"),
    [({"system_prompt": "Be very strict."}, "llm_prompt_template"), ({"model": OTHER_MODEL}, "llm_model_choice")],
)
def test_an_approval_of_other_content_is_open_with_the_present_content(changes: dict[str, Any], kind: str) -> None:
    state = _with(_approved_state(), **changes)
    before = state.to_dict()

    opened = open_unfit_reviews(state)

    row = _row(opened, kind)
    present = OTHER_MODEL if kind == "llm_model_choice" else prompt_review_draft_from_options(state.nodes[0].options)
    assert (row["status"], row["draft"]) == ("pending", present)
    assert [row[key] for key in ("event_id", "accepted_value", "accepted_artifact_hash", "resolved_prompt_template_hash")] == [None] * 4
    other = "llm_prompt_template" if kind == "llm_model_choice" else "llm_model_choice"
    assert _row(opened, other) == _row(state, other)
    assert state.to_dict() == before
    assert open_unfit_reviews(opened) is opened
    assert [site.kind.value for site in interpretation_sites(state)] == [kind]


@pytest.mark.parametrize("damage", [{"resolved_prompt_template_hash": "no hash"}, {"event_id": None}])
def test_a_damaged_approval_is_no_open_review(damage: dict[str, Any]) -> None:
    state = _with_row(_approved_state(), "llm_prompt_template", **damage)

    assert open_unfit_reviews(state) is state
    result = execute_tool("patch_source_options", SOURCE_EDIT, state, _mock_catalog())
    assert not result.success
    assert result.updated_state is state


@pytest.mark.parametrize("live_model", [APPROVED_MODEL, OTHER_MODEL])
def test_the_model_digest_must_attest_the_accepted_answer(live_model: str) -> None:
    state = _with(_approved_state(), model=live_model)
    assert isinstance(
        materialize_state_for_execution(state), CompositionState if live_model == APPROVED_MODEL else InterpretationReviewPending
    )
    damaged = _with_row(state, "llm_model_choice", resolved_prompt_template_hash=stable_hash(OTHER_MODEL))

    assert open_unfit_reviews(damaged) is damaged
    with pytest.raises(InterpretationReviewIntegrityError):
        materialize_state_for_execution(damaged)
    result = execute_tool("patch_source_options", SOURCE_EDIT, damaged, _mock_catalog())
    assert not result.success
    assert result.updated_state is damaged


def test_an_approval_without_an_accepted_text_stops_every_reader() -> None:
    state = _with_row(_approved_state(), "llm_prompt_template", accepted_value=None)

    assert open_unfit_reviews(state) is state
    with pytest.raises(TypeError, match="accepted_value"):
        materialize_state_for_execution(state)
    with pytest.raises(TypeError, match="accepted_value"):
        execute_tool("patch_source_options", SOURCE_EDIT, state, _mock_catalog())


def test_an_approval_without_a_hash_stops_the_run() -> None:
    state = _with_row(_approved_state(), "llm_prompt_template", resolved_prompt_template_hash="no hash")

    with pytest.raises(InterpretationReviewIntegrityError):
        materialize_state_for_execution(state)


def test_a_write_carries_an_approval_open_that_did_not_fit_before_it() -> None:
    state = _with(_approved_state(), system_prompt="Be very strict.")

    result = execute_tool("patch_source_options", SOURCE_EDIT, state, _mock_catalog())

    assert result.success, result.to_dict()
    assert _row(result.updated_state, "llm_prompt_template")["status"] == "pending"
    assert _row(result.updated_state, "llm_model_choice") == _row(state, "llm_model_choice")


@pytest.mark.parametrize("unfit_already", [False, True])
def test_a_write_that_brings_an_approval_in_is_refused(unfit_already: bool) -> None:
    state = _with(_approved_state(), system_prompt="Be very strict.") if unfit_already else _approved_state()
    brought = {**_row(state, "llm_model_choice"), "resolved_prompt_template_hash": stable_hash("some-other-model")}

    result = execute_tool(
        "patch_node_options", {"node_id": NODE, "patch": {INTERPRETATION_REQUIREMENTS_KEY: [brought]}}, state, _mock_catalog()
    )

    assert not result.success
    assert result.updated_state is state
    assert "resolver-owned status 'resolved'" in result.validation.errors[0].message


def _cleanup(mapping: dict[str, str]) -> CompositionState:
    scrape = _node("scrape", "web_scrape", _scrape_options(IDENTITY), output="scraped")
    return _steps(scrape, _node("clean", "field_mapper", {"select_only": True, "mapping": mapping}, input_name="scraped"))


def _with_other_step(state: CompositionState, node_id: str, **changes: Any) -> CompositionState:
    """The stored draft with another step under the same approval, as a write by the tools would never leave it."""
    node = next(node for node in state.nodes if node.id == node_id)
    if "options" in changes:
        changes["options"] = {**deep_thaw(node.options), **changes["options"]}
    return state.with_node(replace(node, **changes))


DECISIONS = [
    pytest.param(_steps(_gate()), "g", GATE_CONDITION_AUTHORED_USER_TERM, {"condition": LOWER}, id="gate"),
    pytest.param(
        _steps(_node("scrape", "web_scrape", _scrape_options(IDENTITY))),
        "scrape",
        WEB_SCRAPE_HTTP_IDENTITY_USER_TERM,
        {"options": {"http": OTHER_IDENTITY}},
        id="web_identity",
    ),
    pytest.param(_unshielded(upstream="scraped"), "model", PROMPT_SHIELD_USER_TERM, {"input": "passed"}, id="shield"),
    pytest.param(
        _cleanup({"url": "url"}), "clean", RAW_HTML_CLEANUP_USER_TERM, {"options": {"mapping": {"url": "address"}}}, id="html_cleanup"
    ),
]


@pytest.mark.parametrize(("steps", "node_id", "user_term", "changes"), DECISIONS)
def test_every_kind_of_decision_about_another_step_is_open(
    steps: CompositionState, node_id: str, user_term: str, changes: dict[str, Any]
) -> None:
    approved = _decided(steps, node_id, user_term, accepted=True)
    assert open_unfit_reviews(approved) is approved
    state = _with_other_step(approved, node_id, **changes)

    [row] = _rows(open_unfit_reviews(state), node_id)

    assert (row["status"], row["draft"]) == ("pending", NO_LLM_TEXT_DRAFT)
    assert (node_id, user_term) in _owed(state)
    assert type(materialize_state_for_execution(state)) is InterpretationReviewPending


def test_cleanup_card_shows_the_mapping_and_fields_removed_by_the_step() -> None:
    approved = _decided(_cleanup({"url": "url"}), "clean", RAW_HTML_CLEANUP_USER_TERM, accepted=True)
    changed = _with_other_step(approved, "clean", options={"mapping": {"url": "address"}})
    after = reconcile_authoritative_reviews(approved, changed, turn_start=approved)
    [row] = _rows(after, "clean")
    assert (row["status"], row["draft"]) == ("pending", NO_LLM_TEXT_DRAFT)
    facts = pipeline_decision_facts(after.nodes[1], after.nodes, user_term=RAW_HTML_CLEANUP_USER_TERM)
    assert [(fact.name, fact.label, fact.value) for fact in facts] == [
        ("select_only", None, "Yes"),
        ("mapping", "url", "address"),
        ("removed_field", None, "content"),
        ("removed_field", None, "fingerprint"),
    ]


@pytest.mark.parametrize(("steps", "node_id", "user_term", "changes"), DECISIONS)
def test_a_write_beside_an_unfit_decision_carries_it_open(
    steps: CompositionState, node_id: str, user_term: str, changes: dict[str, Any]
) -> None:
    before = _with_other_step(_decided(steps, node_id, user_term, accepted=True), node_id, **changes)

    after = reconcile_authoritative_reviews(before, replace(before, version=before.version + 1), turn_start=before)

    assert [row["status"] for row in _rows(after, node_id)] == ["pending"]


def test_a_write_beside_a_shield_decision_from_another_way_keeps_no_words_of_the_llm() -> None:
    approved = _decided(_unshielded(upstream="rows"), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    before = _with_other_step(approved, "model", input="scraped")

    after = reconcile_authoritative_reviews(before, replace(before, version=before.version + 1), turn_start=before)

    [row] = _rows(after, "model")
    assert (row["status"], row["draft"]) == ("pending", NO_LLM_TEXT_DRAFT)


@pytest.mark.parametrize(("steps", "node_id", "user_term", "changes"), DECISIONS)
def test_a_write_brings_no_accepted_decision_in(steps: CompositionState, node_id: str, user_term: str, changes: dict[str, Any]) -> None:
    """The step had no decision; the write carries one that calls itself accepted."""
    brought = _with_other_step(_decided(steps, node_id, user_term, accepted=True), node_id, **changes)

    after = reconcile_authoritative_reviews(steps, brought, turn_start=steps)

    assert [row["status"] for row in _rows(after, node_id)] == ["pending"]


def test_a_shield_on_the_way_settles_an_unfit_shield_decision() -> None:
    before = _with_other_step(
        _decided(_unshielded(upstream="scraped"), "model", PROMPT_SHIELD_USER_TERM, accepted=True), "model", input="passed"
    )

    after = reconcile_authoritative_reviews(before, _shielded(before), turn_start=before)

    assert _rows(after, "model") == []


def test_a_damaged_decision_is_asked_again_on_the_step_under_another_name() -> None:
    """Both writes in one turn."""
    approved = _decided(_unshielded(upstream="scraped"), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    [row] = _rows(approved, "model")
    damaged = _with_other_step(approved, "model", options={INTERPRETATION_REQUIREMENTS_KEY: [{**row, "accepted_artifact_hash": "no hash"}]})
    assert open_unfit_reviews(damaged) is damaged

    removed = reconcile_authoritative_reviews(
        damaged, replace(damaged, nodes=tuple(node for node in damaged.nodes if node.id != "model")), turn_start=damaged
    )
    model = next(node for node in _unshielded(upstream="scraped").nodes if node.id == "model")
    added = reconcile_authoritative_reviews(
        removed, replace(removed, nodes=(*removed.nodes, replace(model, id="reader"))), turn_start=damaged
    )

    assert ("reader", PROMPT_SHIELD_USER_TERM) in _owed(added)


def _with_profile(state: CompositionState) -> CompositionState:
    node = state.nodes[0]
    options = {key: value for key, value in deep_thaw(node.options).items() if key not in ("model", "provider", "api_key")}
    return state.with_node(replace(node, options={**options, "profile": "standard"}))


@pytest.mark.parametrize("model", ["accepted", "open", "file"])
def test_the_model_review_goes_when_a_profile_supplies_the_model(model: str) -> None:
    state = _approved_state()
    if model == "open":
        state = reconcile_authoritative_reviews(state, _with(state, model=OTHER_MODEL), turn_start=state)
        assert _row(state, "llm_model_choice")["status"] == "pending"
    elif model == "file":
        state = _with(state, model={"blob_ref": "00000000-0000-4000-8000-000000000001", "mode": "inline_content", "sha256": "0" * 64})

    after = reconcile_authoritative_reviews(state, _with_profile(state), turn_start=state)

    assert [row["kind"] for row in _rows(after, NODE)] == ["llm_prompt_template"]
    assert _row(after, "llm_prompt_template") == _row(state, "llm_prompt_template")
    assert type(materialize_state_for_execution(after)) is CompositionState


def test_a_stored_model_review_beside_a_profile_stops_neither_a_run_nor_a_write() -> None:
    stored = _with_profile(_approved_state())
    assert _row(stored, "llm_model_choice")["status"] == "resolved"
    assert type(materialize_state_for_execution(stored)) is CompositionState

    after = reconcile_authoritative_reviews(stored, replace(stored, version=stored.version + 1), turn_start=stored)

    assert [row["kind"] for row in _rows(after, NODE)] == ["llm_prompt_template"]


def test_a_model_of_its_own_after_a_profile_is_asked_again() -> None:
    approved = _approved_state()
    profiled = reconcile_authoritative_reviews(approved, _with_profile(approved), turn_start=approved)

    after = reconcile_authoritative_reviews(profiled, approved, turn_start=profiled)

    assert _row(after, "llm_model_choice")["status"] == "pending"
    assert [site.kind.value for site in interpretation_sites(after)] == ["llm_model_choice"]


@pytest.mark.parametrize("decision", [GATE_CONDITION_AUTHORED_USER_TERM, WEB_SCRAPE_HTTP_IDENTITY_USER_TERM, PROMPT_SHIELD_USER_TERM])
def test_an_accepted_decision_on_a_step_of_another_kind_goes_with_the_next_write_of_that_step(decision: str) -> None:
    plain = _node("g", "passthrough", {"schema": {"mode": "observed"}})
    row = {**_rows(_decided(_steps(plain), "g", decision, accepted=False), "g")[0], "status": "resolved"}
    row |= {"event_id": "event-1", "accepted_value": "Yes.", "accepted_artifact_hash": stable_hash("another kind of step")}
    stored = _steps(replace(plain, options={**plain.options, INTERPRETATION_REQUIREMENTS_KEY: [row]}))
    with pytest.raises(InterpretationReviewIntegrityError):
        materialize_state_for_execution(stored)
    write = {
        "id": "g",
        "node_type": "transform",
        "plugin": "passthrough",
        "input": "rows",
        "on_success": "main",
        "on_error": "discard",
        "options": {"schema": {"mode": "observed"}},
    }

    result = execute_tool("upsert_node", write, stored, create_catalog_service())

    assert result.success, result.to_dict()
    assert _rows(result.updated_state, "g") == []
    assert type(materialize_state_for_execution(result.updated_state)) is CompositionState


@pytest.mark.parametrize(
    ("changes", "patch", "kind"),
    [
        ({"system_prompt": "Be very strict."}, {"temperature": 0.5}, "llm_prompt_template"),
        ({"system_prompt": "Be very strict."}, {"system_prompt": "Be kind."}, "llm_prompt_template"),
        ({"system_prompt": "Be very strict."}, {"system_prompt": APPROVED_SYSTEM}, "llm_prompt_template"),
        ({"model": OTHER_MODEL}, {"temperature": 0.5}, "llm_model_choice"),
        ({"model": OTHER_MODEL}, {"model": "openai/gpt-4.1"}, "llm_model_choice"),
        ({"model": OTHER_MODEL}, {"model": APPROVED_MODEL}, "llm_model_choice"),
    ],
    ids=["same prompt", "third prompt", "approved prompt", "same model", "third model", "approved model"],
)
def test_a_write_of_the_step_itself_asks_about_what_it_holds_then(changes: dict[str, Any], patch: dict[str, Any], kind: str) -> None:
    """Also when the write goes back to the approved content: the review was open, and only the user closes it."""
    approved = _approved_state()
    assert approved.nodes[0].options["system_prompt"] == APPROVED_SYSTEM
    assert approved.nodes[0].options["model"] == APPROVED_MODEL
    changed = _with_stored_digest(_with(approved, **changes))

    result = execute_tool("patch_node_options", {"node_id": NODE, "patch": patch}, changed, _mock_catalog())

    assert result.success, result.to_dict()
    options = result.updated_state.nodes[0].options
    present = options["model"] if kind == "llm_model_choice" else prompt_review_draft_from_options(options)
    row = _row(result.updated_state, kind)
    assert (row["status"], row["draft"]) == ("pending", present)
    assert [site.kind.value for site in interpretation_sites(result.updated_state)] == [kind]
