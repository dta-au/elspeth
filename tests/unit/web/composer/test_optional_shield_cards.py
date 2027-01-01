"""Optional protection is a model choice and a human acknowledgement."""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from elspeth.cli import _prompt_shield_advice
from elspeth.contracts.composer_interpretation import InterpretationSurfaceOrigin
from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.core.config import ElspethSettings
from elspeth.web.composer.interpretation_surfacing import prepare_pending_interpretation_event_drafts_for_state
from elspeth.web.composer.planner_authoring_aids import build_planner_authoring_aids
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import _common
from elspeth.web.composer.tools.sessions import build_set_pipeline_candidate
from elspeth.web.composer.yaml_importer import composition_state_from_runtime_yaml
from elspeth.web.interpretation_state import (
    PROMPT_SHIELD_USER_TERM,
    _prompt_shield_artifact_hash,
    interpretation_sites,
    keep_matching_shield_decisions,
    pending_execution_interpretation_sites,
    pipeline_decision_facts,
    prompt_shield_recommendation_warning_groups,
    reconcile_authoritative_reviews,
    with_prompt_shield_reviews,
)
from elspeth.web.sessions.routes.sessions import _reopen_fork_prompt_reviews
from tests.unit.web.composer.test_decision_rows_stay_owed import (
    SHIELD_OPTIONS,
    _decided,
    _node,
    _shield_rows,
    _shielded,
    _state,
    _unshielded,
)
from tests.unit.web.composer.test_planner_authoring_aids import _trained_view
from tests.unit.web.composer.test_set_pipeline_candidate import (
    _empty_state,
    _short_form_shield_review,
    _structured_llm_args,
    _trained_context,
)
from tests.unit.web.composer.test_tools import execute_tool


def _cards(state: CompositionState) -> list[str]:
    cohort = prepare_pending_interpretation_event_drafts_for_state(
        state,
        surface_origin=InterpretationSurfaceOrigin.YAML_IMPORT,
        model_identifier=None,
        model_version=None,
        provider=None,
        composer_skill_hash=None,
        skip_unsurfaceable=True,
    )
    return [draft.llm_draft for draft in cohort if draft.user_term == PROMPT_SHIELD_USER_TERM]


@pytest.mark.parametrize("authored", [False, True])
def test_pipeline_candidate_prepares_one_human_decision_even_when_omitted(tmp_path: Path, authored: bool) -> None:
    args = _structured_llm_args(tmp_path)
    if authored:
        args["nodes"][0]["options"]["interpretation_requirements"] = [_short_form_shield_review()]
    candidate = build_set_pipeline_candidate(args, _empty_state(), _trained_context(data_dir=tmp_path))
    assert candidate.acceptable, candidate.result.to_dict()
    assert candidate.result.applied_component is None
    state = candidate.result.updated_state
    [draft] = _cards(state)
    if authored:
        assert draft == _short_form_shield_review()["draft"]
    else:
        assert "steer" in draft
    assert not prompt_shield_recommendation_warning_groups(state)
    assert [node.plugin for node in state.nodes] == ["llm"]


def _add_shield_and_picture(args: dict[str, Any], *, shield: bool, image: bool) -> None:
    [model] = args["nodes"]
    if shield:
        model["input"] = "checked"
        args["nodes"].insert(
            0,
            {
                "id": "guard",
                "node_type": "transform",
                "plugin": "azure_prompt_shield",
                "input": "rows",
                "on_success": "checked",
                "on_error": "discard",
                "options": {**SHIELD_OPTIONS, "api_key": {"secret_ref": "AZURE_CONTENT_SAFETY_KEY"}, "fields": "all"},
            },
        )
    if image:
        schema = args["source"]["options"]["schema"]
        schema["fields"].append("photo: str")
        schema["guaranteed_fields"] = ["text", "photo"]
        model["options"]["image_inputs"] = [{"field": "photo", "format": "png"}]


def test_full_replacement_follows_coverage_without_copying_a_stale_reason(tmp_path: Path) -> None:
    context = _trained_context(data_dir=tmp_path)
    state = _empty_state()
    for shield, image, reason in [
        (True, False, None),
        (False, False, "writes the text"),
        (True, True, "supplies the image"),
        (False, True, "text or image"),
        (True, False, None),
    ]:
        args = _structured_llm_args(tmp_path)
        _add_shield_and_picture(args, shield=shield, image=image)
        candidate = build_set_pipeline_candidate(args, state, context)
        assert candidate.acceptable, candidate.result.to_dict()
        state = candidate.result.updated_state
        assert [n.id for n in state.nodes] == [n["id"] for n in args["nodes"]]
        if reason is None:
            assert not _cards(state)
        else:
            [draft] = _cards(state)
            assert reason in draft


def _image(state: CompositionState) -> CompositionState:
    model = state.nodes[-1]
    return state.with_node(replace(model, options={**model.options, "image_inputs": [{"field": "photo", "format": "png"}]}))


def test_adding_a_picture_reopens_a_text_decision_on_the_same_links() -> None:
    accepted = _decided(_unshielded(upstream="scraped"), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    assert not _cards(accepted)
    edited = reconcile_authoritative_reviews(accepted, _image(accepted), turn_start=accepted)
    assert [site.component_id for site in interpretation_sites(edited) if site.user_term == PROMPT_SHIELD_USER_TERM] == ["model"]


@pytest.mark.parametrize(
    "change,reopens",
    [
        ({"prompt_template": "Read {{ row.content }}"}, False),
        ({"model": "replacement"}, False),
        ({"temperature": 0.2}, False),
        ({"response_field": "answer"}, False),
        ({"queries": [{"name": "renamed", "input_fields": {"alias": "other"}}]}, False),
        ({"required_input_fields": ["title", "content"]}, False),
        ({"required_input_fields": ["title", "body"]}, True),
        ({"queries": [{"name": "first", "input_fields": {"x": "body"}}]}, True),
    ],
)
def test_only_inputs_change_the_decision(change: dict[str, object], reopens: bool) -> None:
    state = _unshielded(upstream="scraped")
    model = state.nodes[-1]
    options = {
        **model.options,
        "required_input_fields": ["content", "title"],
        "queries": [{"name": "first", "input_fields": {"x": "other"}}],
    }
    before = _decided(state.with_node(replace(model, options=options)), model.id, PROMPT_SHIELD_USER_TERM, accepted=True)
    edit = before.with_node(replace(model, options={**before.nodes[-1].options, **change}))
    after = reconcile_authoritative_reviews(before, edit, turn_start=before)
    [row] = _shield_rows(after)
    assert row["status"] == ("pending" if reopens else "resolved")
    if not reopens:
        assert _shield_rows(after) == _shield_rows(before)


def test_an_image_needs_review_even_beside_a_working_text_shield() -> None:
    covered = _shielded(_unshielded(upstream="scraped"))
    assert not prompt_shield_recommendation_warning_groups(covered)
    [(component, warning)] = prompt_shield_recommendation_warning_groups(_image(covered))
    assert component == "node:model"
    assert "image" in warning


@pytest.mark.parametrize("analyzer,expected", [("prebuilt-read", False), ("prebuilt-layout", False), ("custom", True)])
def test_document_review_depends_on_the_analyzer(analyzer: str, expected: bool) -> None:
    state = _state(_node("read", "azure_content_understanding", {"analyzer_id": analyzer, "source_field": "input_file"}))
    warnings = prompt_shield_recommendation_warning_groups(state)
    assert bool(warnings) is expected
    _, snapshot = _trained_view()
    cards = _cards(with_prompt_shield_reviews(state, snapshot))
    assert bool(cards) is expected
    if expected:
        [(component, warning)] = warnings
        assert component == "node:read"
        assert warning.startswith("Azure Content Understanding node 'read'")
        assert "prebuilt" not in warning and "you can go on" in warning
        [draft] = cards
        assert "prebuilt-read or prebuilt-layout" in draft
        [unavailable] = _cards(with_prompt_shield_reviews(state, replace(snapshot, selected=())))
        assert "prebuilt" not in unavailable and unavailable.endswith("You can go on.")


@pytest.mark.parametrize("mode", [ControlMode.RECOMMEND, ControlMode.REQUIRED])
@pytest.mark.parametrize("analyzer,expected", [("prebuilt-read", []), ("prebuilt-layout", []), ("my-custom-analyzer", ["read"])])
def test_document_advice_at_execution(mode: ControlMode, analyzer: str, expected: list[str]) -> None:
    _, snapshot = _trained_view()
    policy = replace(snapshot, control_modes=((PluginCapability.PROMPT_SHIELD, mode),))
    before = _state(_node("read", "azure_content_understanding", {"analyzer_id": analyzer, "source_field": "input_file"}))
    after = with_prompt_shield_reviews(before, policy)
    assert after.nodes[0].options["analyzer_id"] == analyzer
    assert len(_cards(after)) == len(expected)
    assert [s.component_id for s in pending_execution_interpretation_sites(after) if s.user_term == PROMPT_SHIELD_USER_TERM] == expected
    assert with_prompt_shield_reviews(after, policy) is after


def test_required_document_advice_leaves_ordinary_model_alone() -> None:
    _, snapshot = _trained_view()
    policy = replace(snapshot, control_modes=((PluginCapability.PROMPT_SHIELD, ControlMode.REQUIRED),))
    state = _unshielded(upstream="scraped")
    document = _node("read", "azure_content_understanding", {"analyzer_id": "custom", "source_field": "input_file"})
    reviewed = with_prompt_shield_reviews(state.with_node(document), policy)
    assert [s.component_id for s in interpretation_sites(reviewed) if s.user_term == PROMPT_SHIELD_USER_TERM] == ["read"]


def test_optional_shield_instructions_cover_every_model_without_asking() -> None:
    view, _ = _trained_view()
    rules = " ".join(build_planner_authoring_aids(view)["prompt_shield"]["rules"])
    assert "directly before" in rules and "without asking" in rules
    assert "verbatim" not in rules


@pytest.mark.parametrize("query", [False, True])
@pytest.mark.parametrize("declared", [None, [], ["Whole row"]])
def test_whole_row_has_its_own_scope_on_card_and_in_hash(declared: list[str] | None, query: bool) -> None:
    options: dict[str, object] = {}
    if query:
        options["queries"] = [{"name": "first", "input_fields": {"alias": "Whole row"}}]
    base = _node("model", "llm", options)
    node = base if declared is None else replace(base, options={**options, "required_input_fields": declared})
    state = _state(node)
    facts = pipeline_decision_facts(node, state, user_term=PROMPT_SHIELD_USER_TERM)
    assert [f.value for f in facts if f.name == "whole_row"] == (["All columns"] if declared == [] else [])
    fields = {(f.label, f.value) for f in facts if f.name == "model_input"}
    expected = {("Query", "Whole row")} if query else set()
    if declared:
        expected.add(("Text", "Whole row"))
    assert fields == expected
    assert (_prompt_shield_artifact_hash(node, state) == _prompt_shield_artifact_hash(base, _state(base))) is (declared is None)


def test_source_plugin_change_reopens_review_on_the_same_link() -> None:
    before = _decided(_state(_node("model", "llm", {})), "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    edit = before.with_named_source("source", replace(before.sources["source"], plugin="text"))
    [row] = _shield_rows(reconcile_authoritative_reviews(before, edit, turn_start=before))
    assert row["status"] == "pending"


@pytest.mark.parametrize("edit", ["upsert_node", "patch_node_options", "set_metadata"])
def test_edit_stages_the_missing_decision(tmp_path: Path, edit: str) -> None:
    ctx = _trained_context(data_dir=tmp_path)
    model = _structured_llm_args(tmp_path)["nodes"][0]
    state = _state()
    args = model
    if edit in ("patch_node_options", "set_metadata"):
        state = _state(_node("classify", "llm", model["options"]))
        args = {"node_id": "classify", "patch": {"temperature": 0.3}}
        if edit == "set_metadata":
            args = {"patch": {"name": "New name"}}
    source = state.sources["source"]
    schema = _structured_llm_args(tmp_path)["source"]["options"]["schema"]
    state = state.with_named_source("source", replace(source, options={**source.options, "schema": schema}))
    result = execute_tool(edit, args, state, ctx.catalog, plugin_snapshot=ctx.plugin_snapshot, session_id=ctx.session_id)
    assert not result.validation.errors
    assert result.success, result.to_dict()
    [draft] = _cards(result.updated_state)
    assert "steer the model" in draft
    assert not prompt_shield_recommendation_warning_groups(result.updated_state)


@pytest.mark.parametrize("edit", ["upsert_node", "patch_node_options"])
@pytest.mark.parametrize("existing", [False, True])
def test_reviewed_node_echo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str, existing: bool) -> None:
    ctx = _trained_context(data_dir=tmp_path)
    pipeline = _structured_llm_args(tmp_path)
    model = pipeline["nodes"][0]
    state = _state()
    if existing or edit == "patch_node_options":
        state = _state(_node("classify", "llm", model["options"]))
    source = state.sources["source"]
    state = state.with_named_source(
        "source", replace(source, options={**source.options, "schema": pipeline["source"]["options"]["schema"]})
    )
    if existing:
        state = with_prompt_shield_reviews(state, ctx.plugin_snapshot)
    args = dict(model, description="Edited") if edit == "upsert_node" else {"node_id": "classify", "patch": {"temperature": 0.3}}

    def apply_edit() -> Any:
        return execute_tool(edit, args, state, ctx.catalog, plugin_snapshot=ctx.plugin_snapshot, session_id=ctx.session_id)

    result = apply_edit()
    assert result.success and len(_cards(result.updated_state)) == 1
    echo = result.to_dict()["applied_component"]
    assert echo["nodes"] == [_common._serialize_set_pipeline_node(result.updated_state.nodes[0])]
    if not existing:
        # The provisional echo fits, but adding the decision takes it over the limit.
        from elspeth.core.canonical import canonical_json

        monkeypatch.setattr(_common, "_APPLIED_COMPONENT_ECHO_MAX_CANONICAL_BYTES", len(canonical_json(echo).encode()) - 1)
        limited = apply_edit()
        assert limited.success and limited.updated_state == result.updated_state
        assert limited.applied_component is None and _common._ECHO_OMITTED_HINT in limited.post_call_hints


@pytest.mark.parametrize("available,reader", [(True, True), (False, True), (True, False), (False, False)])
def test_media_card_advice_names_only_available_options(available: bool, reader: bool) -> None:
    _, base = _trained_view()
    snapshot = replace(
        base,
        selected=base.selected if available else (),
        available=frozenset(p for p in base.available if reader or p.name in {"llm", "web_scrape", "aws_bedrock_prompt_shield"}),
    )
    bare = _unshielded(upstream="scraped")
    for state, subject in [(_image(bare), "text or image"), (_image(_shielded(bare)), "the image")]:
        reviewed = with_prompt_shield_reviews(state, snapshot)
        [draft] = _cards(reviewed)
        assert subject in draft and "steer the model" in draft and "cannot read the image" in draft
        assert ("text is unchecked" in draft) == (subject == "text or image")
        assert "prebuilt" not in draft
        assert ("document step" in draft) == (available and reader)
        assert ("You can go on." in draft) != (available and reader)
        assert with_prompt_shield_reviews(reviewed, snapshot) is reviewed
        assert not prompt_shield_recommendation_warning_groups(reviewed)


def test_other_document_reader_still_allows_text_extraction() -> None:
    _, base = _trained_view()
    snapshot = replace(base, available=frozenset(p for p in base.available if p.name != "azure_content_understanding"))
    [draft] = _cards(with_prompt_shield_reviews(_image(_unshielded(upstream="scraped")), snapshot))
    assert "document step" in draft and "prebuilt" not in draft


def test_document_input_choice_and_replacement() -> None:
    _, snapshot = _trained_view()
    document = _node("read", "azure_content_understanding", {"analyzer_id": "custom", "source_field": "original"})
    reviewed = with_prompt_shield_reviews(_state(document), snapshot)
    [draft] = _cards(reviewed)
    assert "prebuilt-read or prebuilt-layout" in draft and "cannot read the document" in draft
    accepted = _decided(_state(document), document.id, PROMPT_SHIELD_USER_TERM, accepted=True)
    for key, value in [("source_field", "other"), ("analyzer_id", "prebuilt-read"), ("analyzer_id", "prebuilt-layout")]:
        node = accepted.nodes[0]
        proposed = accepted.with_node(replace(node, options={**node.options, key: value}))
        edited = reconcile_authoritative_reviews(accepted, proposed, turn_start=accepted)
        result = with_prompt_shield_reviews(edited, snapshot)
        assert len(_cards(result)) == (1 if key == "source_field" else 0)
        if key == "analyzer_id":
            assert "interpretation_requirements" not in result.nodes[0].options


def test_optional_and_required_and_replacing_the_shield() -> None:
    _, snapshot = _trained_view()
    required = replace(snapshot, control_modes=((PluginCapability.PROMPT_SHIELD, ControlMode.REQUIRED),))
    state = _unshielded(upstream="scraped")
    assert with_prompt_shield_reviews(state, required) is state
    assert not _cards(state)
    reviewed = with_prompt_shield_reviews(state, replace(snapshot, selected=()))
    [draft] = _cards(reviewed)
    assert "You can go on." in draft and "add a prompt shield" not in draft
    covered = with_prompt_shield_reviews(_shielded(reviewed), snapshot)
    assert not _cards(covered) and not prompt_shield_recommendation_warning_groups(covered)
    removed = reconcile_authoritative_reviews(covered, state, turn_start=covered)
    [again] = _cards(with_prompt_shield_reviews(removed, snapshot))
    assert "add a prompt shield" in again


def test_acknowledgement_follows_the_same_inputs_on_reload_revert_and_fork() -> None:
    _, snapshot = _trained_view()
    state = _unshielded(upstream="scraped")
    accepted = _decided(state, "model", PROMPT_SHIELD_USER_TERM, accepted=True)
    pending = with_prompt_shield_reviews(state, snapshot)
    assert len(_cards(pending)) == 1
    reverted = keep_matching_shield_decisions(accepted, pending)
    raw = reverted.to_dict()
    _reopen_fork_prompt_reviews(raw["nodes"])
    restored = CompositionState.from_dict(raw)
    assert _shield_rows(restored) == _shield_rows(accepted)
    assert not _cards(with_prompt_shield_reviews(restored, snapshot))
    unrelated = replace(restored, metadata=replace(restored.metadata, name="A different title"), nodes=tuple(reversed(restored.nodes)))
    assert _shield_rows(reconcile_authoritative_reviews(restored, unrelated, turn_start=restored)) == _shield_rows(accepted)
    assert len(_cards(keep_matching_shield_decisions(accepted, _image(pending)))) == 1


def test_standalone_mcp_preview_cannot_leave_the_advice_to_a_web_card(tmp_path: Path) -> None:
    from elspeth.composer_mcp.server import _dispatch_tool
    from elspeth.web.dependencies import create_catalog_service

    _, snapshot = _trained_view()
    bare = _unshielded(upstream="scraped")
    catalog = create_catalog_service()
    for state, count in [(bare, 1), (with_prompt_shield_reviews(bare, snapshot), 1), (_shielded(bare), 0)]:
        response = _dispatch_tool("preview_pipeline", {}, state, catalog, tmp_path)
        assert response["success"]
        messages = [entry["message"] for entry in response["validation"]["warnings"] if "steer the model" in entry["message"]]
        assert len(messages) == count
        assert all(message.count(".") == 1 for message in messages)


def test_runtime_yaml_import_and_cli_use_the_same_finding() -> None:
    import yaml

    _, snapshot = _trained_view()
    raw = {
        "sources": {"src": {"plugin": "csv", "on_success": "rows", "options": {"on_validation_failure": "discard"}}},
        "transforms": [
            {
                "name": "model",
                "input": "rows",
                "plugin": "llm",
                "on_error": "discard",
                "on_success": "out",
                "options": {"prompt_template": "Read {{ row.body }}", "required_input_fields": ["body"]},
            }
        ],
        "sinks": {"out": {"plugin": "csv", "on_write_failure": "discard"}},
    }
    imported = composition_state_from_runtime_yaml(yaml.safe_dump(raw))
    [message] = _prompt_shield_advice(ElspethSettings.model_validate(raw))
    assert message.count(".") == 1 and "steer the model" in message
    assert prompt_shield_recommendation_warning_groups(imported) == (("node:model", message),)
    reviewed = with_prompt_shield_reviews(imported, snapshot)
    assert len(_cards(reviewed)) == 1
    assert not prompt_shield_recommendation_warning_groups(reviewed)
