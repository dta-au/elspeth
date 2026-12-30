"""An LLM step that names its own model and holds a prompt in each query.

On the Web such a step also needs a profile before it can run; the draft says
that first. It needs no common ``prompt_template``. Its model choice is reviewed
on a card like that of any other step. A card is offered exactly when the event
writer can write it. Only prompt approval waits for all the text.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.sessions.routes.composer.test_import_missing_prompt_files import COMMON, NODE, _import, _yaml
from tests.unit.web.sessions.test_converters import _make_record
from tests.unit.web.sessions.test_import_source_binding_prompt_file import _Env
from tests.unit.web.sessions.test_routes import _close_app_session_engines as _close_app_session_engines

from elspeth.contracts.composer_interpretation import InterpretationKind, InterpretationSurfaceOrigin
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.interpretation_surfacing import (
    _backend_surface_args_for_site,
    surface_pending_interpretation_reviews_for_state,
    unsurfaceable_pending_interpretation_review_sites,
)
from elspeth.web.composer.tools._common import _options_with_default_prompt_template_review
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.interpretation_state import (
    PROMPT_SHIELD_USER_TERM,
    InterpretationReviewPending,
    interpretation_sites,
    materialize_state_for_execution,
)
from elspeth.web.sessions.converters import composition_save_columns, state_from_record
from elspeth.web.sessions.pending_interpretation import StoredDraft, _find_llm_transform_node
from elspeth.web.sessions.protocol import CompositionStateData, InterpretationPlaceholderConsumedError

OWN_PROMPTS = (
    "    queries:\n"
    "      q01: {input_fields: {review: review}, template: \"ONE {{ row['review'] }}\"}\n"
    "      q02: {input_fields: {review: review}, template: \"TWO {{ row['review'] }}\"}\n"
)


ONE_WITHOUT = OWN_PROMPTS.replace(", template: \"TWO {{ row['review'] }}\"", "")
MODEL = "anthropic/claude-sonnet-4.6"
BOTH = {InterpretationKind.LLM_PROMPT_TEMPLATE, InterpretationKind.LLM_MODEL_CHOICE}
MODEL_SITE = (NODE, f"llm_model_choice:{NODE}", InterpretationKind.LLM_MODEL_CHOICE)
SHIELD_SITE = (NODE, PROMPT_SHIELD_USER_TERM, InterpretationKind.PIPELINE_DECISION)
PROMPT_SITE = (NODE, f"llm_prompt_template:{NODE}", InterpretationKind.LLM_PROMPT_TEMPLATE)

SHAPES = [
    pytest.param(OWN_PROMPTS, True, id="a-prompt-in-each-query"),
    pytest.param(ONE_WITHOUT, False, id="one-query-without-a-prompt"),
    pytest.param(COMMON + ONE_WITHOUT, True, id="common-prompt-and-queries"),
    pytest.param(COMMON, True, id="common-prompt-only"),
    pytest.param("", False, id="no-prompt-at-all"),
]


def _own_model_yaml(node_options: str) -> str:
    yaml = _yaml(node_options, marker="").replace("    profile: task-role\n", f"    model: {MODEL}\n")
    assert "profile:" not in yaml
    return yaml


@pytest.mark.asyncio
@pytest.mark.parametrize(("node_options", "complete"), SHAPES)
async def test_import_offers_both_cards_or_saves_a_draft_that_cannot_run(tmp_path: Path, node_options: str, complete: bool) -> None:
    env = _Env(tmp_path)
    session_id = await env.session()

    response = await _import(env, session_id, _own_model_yaml(node_options))

    assert response.status_code == 200, response.text
    pending = await env.pending(session_id)
    expected = [PROMPT_SITE, MODEL_SITE, SHIELD_SITE] if complete else [MODEL_SITE, SHIELD_SITE]
    assert sorted((event.affected_node_id, event.user_term, event.kind) for event in pending) == sorted(expected)
    if not complete:
        assert response.json()["is_valid"] is False
        record = await env.service.get_current_state(session_id)
        assert record is not None
        assert isinstance(materialize_state_for_execution(state_from_record(record)), InterpretationReviewPending)
        [choice] = [event for event in pending if event.kind is InterpretationKind.LLM_MODEL_CHOICE]
        resolved = env.client.post(
            f"/api/sessions/{session_id}/interpretations/{choice.id}/resolve",
            json={"choice": "accepted_as_drafted"},
        )
        assert resolved.status_code == 200, resolved.text
        assert resolved.json()["event"]["accepted_value"] == MODEL
        [shield] = await env.pending(session_id)
        assert (shield.affected_node_id, shield.user_term, shield.kind) == SHIELD_SITE
        decided = env.client.post(
            f"/api/sessions/{session_id}/interpretations/{shield.id}/resolve",
            json={"choice": "accepted_as_drafted"},
        )
        assert decided.status_code == 200, decided.text
        assert await env.pending(session_id) == []
        head = await env.service.get_current_state(session_id)
        assert head is not None and not head.is_valid
        assert state_from_record(head).nodes[0].options["model"] == MODEL


@pytest.mark.asyncio
@pytest.mark.parametrize(("node_options", "complete"), SHAPES)
async def test_a_chat_turn_offers_the_model_card_in_the_same_cases(tmp_path: Path, node_options: str, complete: bool) -> None:
    """The surfacer that a Composer turn runs over the draft it saved."""
    env = _Env(tmp_path)
    session_id = await env.session()
    state = composition_state_from_runtime_yaml(_own_model_yaml(node_options))
    with fenced_operation_context(env.service._engine, str(session_id), operation_kind=SessionOperationKind.COMPOSE) as context:
        document = state.to_dict()
        record = await env.service.save_composition_state(
            session_id,
            CompositionStateData(
                sources=document["sources"],
                nodes=document["nodes"],
                edges=document["edges"],
                outputs=document["outputs"],
                metadata_=document["metadata"],
                is_valid=False,
            ),
            provenance="session_seed",
            session_operation_context=context,
        )
        await surface_pending_interpretation_reviews_for_state(
            state,
            sessions_service=env.service,
            session_id=str(session_id),
            current_state_id=str(record.id),
            surface_origin=InterpretationSurfaceOrigin.COMPOSER_LLM,
            model_identifier="test",
            model_version="test",
            provider="test",
            composer_skill_hash="0" * 64,
            session_operation_context=context,
        )

    model_cards = [event for event in await env.pending(session_id) if event.kind is InterpretationKind.LLM_MODEL_CHOICE]
    assert len(model_cards) == 1
    assert model_cards[0].llm_draft == MODEL
    assert any(event.kind is InterpretationKind.LLM_PROMPT_TEMPLATE for event in await env.pending(session_id)) is complete


NOT_TEXT = OWN_PROMPTS.replace("\"TWO {{ row['review'] }}\"", "42")


@pytest.mark.parametrize(("node_options", "complete"), [*SHAPES, pytest.param(NOT_TEXT, False, id="a-prompt-that-is-not-text")])
def test_the_check_and_the_writer_give_one_answer(node_options: str, complete: bool) -> None:
    state = composition_state_from_runtime_yaml(_own_model_yaml(node_options))
    sites = [site for site in interpretation_sites(state) if site.kind in BOTH]
    assert InterpretationKind.LLM_MODEL_CHOICE in {site.kind for site in sites}

    stored = StoredDraft(_make_record(**composition_save_columns(state), version=state.version, is_valid=False))
    for site in sites:
        choice = site.kind is InterpretationKind.LLM_MODEL_CHOICE
        expected = node_options != NOT_TEXT if choice else complete
        offered = _backend_surface_args_for_site(state, site) is not None
        try:
            _find_llm_transform_node(stored, affected_node_id=NODE, context="test", model_choice=choice)
            writable = True
        except InterpretationPlaceholderConsumedError:
            writable = False
        assert (offered, writable) == (expected, expected)


def test_review_guard_accepts_a_prompt_in_each_query_without_a_common_prompt() -> None:
    from elspeth.web.composer.tools.sessions import _assert_affected_component

    state = composition_state_from_runtime_yaml(_own_model_yaml(OWN_PROMPTS))
    site = next(site for site in interpretation_sites(state) if site.kind is InterpretationKind.LLM_PROMPT_TEMPLATE)
    draft = _assert_affected_component(state, NODE, site.kind, site.user_term)
    assert draft is not None and "ONE" in draft and "TWO" in draft


def test_a_pending_prompt_review_waits_when_its_prompt_is_removed() -> None:
    """The review row of a single-prompt step stays; no card is offered and nothing raises until a prompt is back."""
    state = composition_state_from_runtime_yaml(_own_model_yaml(COMMON))
    node = next(node for node in state.nodes if node.id == NODE)
    reviewed = _options_with_default_prompt_template_review(node_id=NODE, plugin="llm", options=node.options)
    emptied = state.with_node(replace(node, options={**reviewed, "prompt_template": None}))
    sites = [site for site in interpretation_sites(emptied) if site.kind is InterpretationKind.LLM_PROMPT_TEMPLATE]
    assert len(sites) == 1

    assert _backend_surface_args_for_site(emptied, sites[0]) is None
    assert unsurfaceable_pending_interpretation_review_sites(emptied) == ()


@pytest.mark.asyncio
async def test_an_import_with_a_prompt_that_is_not_text_says_so(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    session_id = await env.session()
    response = await _import(env, session_id, _own_model_yaml(NOT_TEXT))
    assert response.status_code == 400, response.text
    assert "Every prompt of such a step must be text" in response.json()["detail"]


@pytest.mark.asyncio
async def test_a_draft_whose_only_prompt_was_a_file_neither_runs_nor_exports(tmp_path: Path) -> None:
    """The export took the one prompt of a step with its own model: the import keeps the draft, and nothing calls it ready."""
    env = _Env(tmp_path)
    session_id = await env.session()
    line = f'# redacted-node: {NODE} stripped=blob-linkage options=["prompt_template"]\n'

    imported = await _import(env, session_id, line + _own_model_yaml(""))

    assert imported.status_code == 200, imported.text
    assert imported.json()["is_valid"] is False
    assert [(event.affected_node_id, event.user_term, event.kind) for event in await env.pending(session_id)] == [MODEL_SITE, SHIELD_SITE]
    record = await env.service.get_current_state(session_id)
    assert record is not None
    # The run asks this first; an open review stops it.
    gate = materialize_state_for_execution(state_from_record(record))
    assert isinstance(gate, InterpretationReviewPending)
    assert [(site.component_id, site.user_term, site.kind) for site in gate.sites] == [MODEL_SITE, SHIELD_SITE]
    exported = env.client.get(f"/api/sessions/{session_id}/state/yaml")
    assert exported.status_code == 409, exported.text
    assert "yaml" not in exported.json()
