"""Facts the composer guidance states about its tools, each checked against the tool.

A test here runs the behaviour first and then reads the served text, so a text
that promises something else fails.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from elspeth.contracts.freeze import deep_thaw
from elspeth.plugins.transforms.file_inject import FileInject, FileInjectConfig
from elspeth.web.composer import skills
from elspeth.web.composer.state import CompositionState
from elspeth.web.composer.tools import ToolResult, get_tool_definitions
from elspeth.web.composer.tools.generation import explain_validation_code
from elspeth.web.composer.tools.sources import _REBIND_FIT_NOTE, _REBIND_OPTIONS_NOTE
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution._validation_materialization import FileInjectContentRefusal
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    VAGUE_TERM_QUERY_OVERRIDE_REPAIR,
    pending_execution_interpretation_sites,
)
from tests.unit.web.composer import test_blob_inline_tools as blob_tools
from tests.unit.web.composer.test_set_pipeline_candidate import _structured_llm_args, _trained_context
from tests.unit.web.composer.test_set_pipeline_review_finalization import _wire_pending_tone_review
from tests.unit.web.composer.test_source_rebind_keeps_description import _empty_state, _execute, _upload_csv
from tests.unit.web.composer.test_taught_repairs import _propose
from tests.unit.web.composer.test_tools import execute_tool
from tests.unit.web.composer.tools.test_interpretation_requirement_admission import _catalog, _node_writer_result

blob_env = blob_tools.blob_env


def _skill(name: str) -> str:
    return " ".join(resources.files(skills).joinpath(f"{name}.md").read_text().split())


def _description(tool: str) -> str:
    (definition,) = [definition for definition in get_tool_definitions() if definition["name"] == tool]
    return str(definition["description"])


# --- rebinding a source -------------------------------------------------------------------------

_SINGLE, _PLURAL = "set_source_from_blob", "set_source_from_blobs"
_CONFIGURED = {"delimiter": ";", "schema": {"mode": "flexible", "fields": ["order_id: int", "total: int"]}}


def _bind(
    env: dict[str, Any], tool: str, blob_id: str, state: CompositionState, *, options: Mapping[str, Any] | None = None, **extra: Any
) -> ToolResult:
    arguments = {"on_success": "rows", "on_validation_failure": "discard", **extra}
    arguments |= {"blob_id": blob_id} if tool == _SINGLE else {"blob_ids": [blob_id]}
    if options is not None:
        arguments["options"] = deepcopy(dict(options))
    result = _execute(tool, arguments, state, env)
    assert result.success is True, [error.message for error in result.validation.errors]
    return result


def _options(result: ToolResult) -> dict[str, Any]:
    return dict(deep_thaw(result.updated_state.sources["source"].options))


def _kept_options_lines(result: ToolResult) -> list[str]:
    return [hint.text for hint in result.post_call_hints if "kept its stored options" in hint.text]


def test_rebinding_one_file_keeps_or_replaces_options(blob_env: dict[str, Any]) -> None:
    first = _upload_csv(blob_env, "a.csv", "order_id;total\n1;10\n")
    second = _upload_csv(blob_env, "b.csv", "order_id;total\n2;20\n")
    bound = _bind(blob_env, _SINGLE, first, _empty_state(), options=_CONFIGURED)
    assert _kept_options_lines(bound) == []

    omitted = _bind(blob_env, _SINGLE, second, bound.updated_state)
    kept = _options(omitted)
    assert {key: kept[key] for key in _CONFIGURED} == _CONFIGURED
    assert kept["blob_ref"] == second
    assert kept["path"] != _options(bound)["path"]
    assert _kept_options_lines(omitted) == [
        "Source 'source' kept its stored options (delimiter, schema); send options to replace them all."
    ]
    assert omitted.applied_component is not None
    assert "server_owned_metadata_note" not in omitted.data  # the caller echoed nothing

    supplied = _bind(blob_env, _SINGLE, second, bound.updated_state, options={"schema": {"mode": "observed"}})
    assert "delimiter" not in _options(supplied)
    assert "fields" not in _options(supplied)["schema"]
    assert _kept_options_lines(supplied) == []


def test_rebinding_several_files_keeps_options(blob_env: dict[str, Any]) -> None:
    configured = {"schema": {"mode": "flexible", "fields": ["blob_filename: str"]}}
    first = _upload_csv(blob_env, "a.csv", "order_id\n1\n")
    second = _upload_csv(blob_env, "b.csv", "order_id\n2\n")
    bound = _bind(blob_env, _PLURAL, first, _empty_state(), options=configured)

    omitted = _bind(blob_env, _PLURAL, second, bound.updated_state)
    assert _options(omitted)["schema"] == _options(bound)["schema"]
    assert [entry["blob_id"] for entry in _options(omitted)["blobs"]] == [second]
    assert len(_kept_options_lines(omitted)) == 1

    supplied = _bind(blob_env, _PLURAL, second, bound.updated_state, options={"schema": {"mode": "observed"}})
    assert _options(supplied)["schema"]["mode"] == "observed"


def test_another_plugin_never_inherits_options(blob_env: dict[str, Any]) -> None:
    first = _upload_csv(blob_env, "a.csv", "order_id;total\n1;10\n")
    bound = _bind(blob_env, _SINGLE, first, _empty_state(), options=_CONFIGURED)

    rows = _bind(blob_env, _PLURAL, first, bound.updated_state)
    assert rows.updated_state.sources["source"].plugin == "blob_rows"
    assert "delimiter" not in _options(rows)
    assert _kept_options_lines(rows) == []

    # A plugin that needs a schema refuses the call, so nothing came from the csv source.
    arguments = {"blob_id": first, "plugin": "json", "on_success": "rows", "on_validation_failure": "discard"}
    refused = _execute(_SINGLE, arguments, bound.updated_state, blob_env)
    assert "schema: Field required" in refused.validation.errors[0].message
    assert refused.updated_state is bound.updated_state


def test_a_stored_tab_needs_an_explicit_replacement(blob_env: dict[str, Any]) -> None:
    tabbed = _upload_csv(blob_env, "a.tsv", "order_id\ttotal\n1\t10\n")
    plain = _upload_csv(blob_env, "b.csv", "order_id,total\n2,20\n")
    bound = _bind(blob_env, _SINGLE, tabbed, _empty_state(), options={"schema": {"mode": "observed"}})
    assert _options(bound)["delimiter"] == "\t"
    rebound = _execute(_SINGLE, {"blob_id": plain, "on_success": "rows"}, bound.updated_state, blob_env)
    assert not rebound.success and rebound.updated_state is bound.updated_state
    assert rebound.validation.errors[0].message == (
        "Nothing was changed. The kept delimiter does not split the file. "
        "To split the columns, send all options except blob_ref and set delimiter to ','. "
        "To keep one column, send all options except blob_ref with the original delimiter."
    )
    retry = {"schema": {"mode": "observed"}, "delimiter": ","}
    assert _options(_bind(blob_env, _SINGLE, plain, bound.updated_state, options=retry))["delimiter"] == ","

    # The user's promise about the first file's columns stays with that file.
    source = bound.updated_state.sources["source"]
    promised = replace(source, options={**source.options, "schema": {"mode": "observed", "guaranteed_fields": ["order_id"]}})
    state = replace(bound.updated_state, sources={"source": promised})
    assert _options(_bind(blob_env, _SINGLE, tabbed, state))["schema"] == {"mode": "observed", "guaranteed_fields": ["order_id"]}
    assert _options(_bind(blob_env, _SINGLE, plain, state, options=retry))["schema"] == {"mode": "observed"}


def test_rebind_texts_state_the_options_rule() -> None:
    for tool in (_SINGLE, _PLURAL):
        assert _REBIND_OPTIONS_NOTE in _description(tool)
        # Only the single binding checks what it keeps (test_source_rebind_fit.py).
        assert (_REBIND_FIT_NOTE in _description(tool)) is (tool == _SINGLE)
    skill = _skill("pipeline_composer")
    assert "reuse settings with the same plugin" in skill
    assert "File-specific settings and column guarantees can drop" in skill
    assert "refuses detected header mismatches by name" in skill


def test_a_file_the_composer_wrote_needs_review_on_every_binding(blob_env: dict[str, Any]) -> None:
    def rewrite(blob_id: str) -> ToolResult:
        return blob_tools.execute_tool(
            "update_blob",
            {"blob_id": blob_id, "content": "order_id\n7\n"},
            _empty_state(),
            create_catalog_service(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
            user_message_id="user-message-1",
            user_message_content="Correct the file.",
            composer_model_identifier="openai/gpt-5-mini",
            composer_model_version="gpt-5-mini-2026-05-01",
            composer_provider="openai",
            composer_skill_hash="a" * 64,
            tool_arguments_hash="b" * 64,
        )

    original = _upload_csv(blob_env, "original.csv", "order_id\n1\n")
    protected = rewrite(original)
    assert not protected.success
    assert "Use create_blob to save changed content as a new file and connect that file." in protected.validation.errors[0].message
    # Start with a verbatim copy so only the rewrite introduces model-authored content.
    copy = blob_tools._create_blob(blob_env, filename="a.csv", mime_type="text/csv", content="order_id\n1\n")
    assert copy.success
    copy_id = copy.data["blob_id"]
    assert copy_id != original
    updated = rewrite(copy_id)
    assert updated.success is True
    assert (updated.data["filename"], updated.data["mime_type"]) == ("a.csv", "text/csv")
    arguments = {"blob_ids": [copy_id], "on_success": "rows", "on_validation_failure": "discard"}
    plural = _execute(_PLURAL, arguments, _empty_state(), blob_env)
    assert plural.success
    [review] = _options(plural)[INTERPRETATION_REQUIREMENTS_KEY]
    assert review["kind"] == "invented_source" and "order_id\n7\n" in review["draft"]
    bound = _bind(blob_env, _SINGLE, copy_id, _empty_state(), options={"schema": {"mode": "observed"}})
    assert [row["kind"] for row in _options(bound)[INTERPRETATION_REQUIREMENTS_KEY]] == ["invented_source"]
    inputs = {
        name: {
            "plugin": "csv",
            "blob_id": blob,
            "on_success": "rows",
            "on_validation_failure": "discard",
            "options": {"schema": {"mode": "observed"}},
        }
        for name, blob in (("mine", copy_id), ("uploaded", original))
    }
    output: dict[str, Any] = {"sink_name": "rows", "plugin": "json", "on_write_failure": "discard"}
    output["options"] = {"path": "outputs/rows.json", "schema": {"mode": "observed"}, "collision_policy": "auto_increment", "mode": "write"}
    named = _execute("set_pipeline", {"sources": inputs, "nodes": [], "edges": [], "outputs": [output]}, _empty_state(), blob_env)
    assert named.success, named.validation.errors
    reviews = {name: source.options.get(INTERPRETATION_REQUIREMENTS_KEY, ()) for name, source in named.updated_state.sources.items()}
    [mine] = reviews["mine"]
    assert mine["kind"] == "invented_source" and "order_id\n7\n" in mine["draft"]
    assert reviews["uploaded"] == ()

    assert "Files you saved share one review card per source" in _description(_PLURAL)
    assert "makes the file yours, not the user's" in _description("update_blob")


# --- term reviews -------------------------------------------------------------------------------

_TERM_ROW = {"kind": "vague_term", "user_term": "tone", "draft": "Use a calm tone."}


@pytest.mark.parametrize("writer", ["upsert_node", "patch_node_options", "splice_transform", "set_pipeline"])
def test_every_node_writer_codes_an_unwired_term_alike(writer: str) -> None:
    result, _state = _node_writer_result(writer, "passthrough", [_TERM_ROW], catalog=_catalog())
    assert not result.success
    assert result.validation.errors[0].error_code == "vague_term_unwired"
    assert not {error.error_code for error in result.validation.errors} & {
        "interpretation_review_contract_unsatisfied",
        "vague_term_query_override",
    }


def _tone_state(tmp_path: Path, *, prompt: str, row: bool) -> CompositionState:
    args = _structured_llm_args(tmp_path)
    options = args["nodes"][0]["options"]
    del options["queries"], options["pool_size"]
    options["prompt_template"] = prompt
    if row:
        options[INTERPRETATION_REQUIREMENTS_KEY] = [_TERM_ROW]
    candidate = _propose(args, tmp_path)
    assert candidate.acceptable, candidate.result.validation.errors
    return candidate.result.updated_state


def test_dropping_the_term_row_means_plain_prose_not_a_placeholder(tmp_path: Path) -> None:
    def pending_terms(prompt: str) -> int:
        state = _tone_state(tmp_path, prompt=prompt, row=False)
        return sum(site.kind.value == "vague_term" for site in pending_execution_interpretation_sites(state))

    assert pending_terms("Classify {{ row.text }} in a {{interpretation:tone}} tone") == 1
    assert pending_terms("Classify {{ row.text }} in a calm tone") == 0
    guidance = explain_validation_code("vague_term_unwired")
    assert guidance is not None
    assert "plain prose, with no {{interpretation:<user_term>}} placeholder" in guidance[1]
    assert "keep exactly one" not in guidance[1]


def test_the_wire_refusal_and_the_catalogue_teach_one_repair() -> None:
    from elspeth.web.composer.tools.blobs import _query_file_stranded_term_refusal

    guidance = explain_validation_code("vague_term_query_override")
    assert guidance is not None
    assert guidance[1] == VAGUE_TERM_QUERY_OVERRIDE_REPAIR
    assert VAGUE_TERM_QUERY_OVERRIDE_REPAIR in _query_file_stranded_term_refusal("n", "node:n.options.queries.a.template", 1, node_index=0)
    assert "then needs the user's approval on its own card before the pipeline can run" in VAGUE_TERM_QUERY_OVERRIDE_REPAIR


# --- reading state ------------------------------------------------------------------------------


def test_the_echo_omits_review_status_and_the_component_read_has_it(tmp_path: Path) -> None:
    args = _structured_llm_args(tmp_path)
    (node,) = args["nodes"]
    del node["options"]["queries"][0]["template"]
    _wire_pending_tone_review(node)
    proposed = _propose(args, tmp_path).result.updated_state
    source = proposed.sources["source"]
    # A session file path needs its blob record to be re-sent; this test has no session.
    state = replace(proposed, sources={"source": replace(source, options={**source.options, "path": str(tmp_path / "input.csv")})})
    catalog = create_catalog_service()
    patch = {"node_id": "classify", "patch": {"max_capacity_retry_seconds": 20}}
    edited = execute_tool("patch_node_options", patch, state, catalog, data_dir=str(tmp_path))
    assert edited.success, edited.validation.errors
    assert edited.applied_component is not None
    (echoed,) = deep_thaw(edited.applied_component["nodes"])
    rows = echoed["options"][INTERPRETATION_REQUIREMENTS_KEY]
    assert rows
    assert not any({"id", "status"} & row.keys() for row in rows)
    assert deep_thaw(edited.applied_component["prompt_reviews"]) == [
        {"node_id": "classify", "kind": "llm_prompt_template", "user_term": "llm_prompt_template:classify"}
    ]

    pointer = {"component": "classify", "field_path": f"/options/{INTERPRETATION_REQUIREMENTS_KEY}"}
    read = execute_tool("get_pipeline_state", pointer, edited.updated_state, catalog, data_dir=str(tmp_path))
    assert '"status":"pending"' in str(read.to_dict()).replace(" ", "").replace("\\", "")

    skill = _skill("pipeline_composer")
    assert "Structured prompt reviews appear in `applied_component.prompt_reviews`" in skill
    assert "Review rows omit `id` and `status`" in skill
    assert "`outputs`, `edges` as stored)" not in skill
    assert "Review rows omit `id` and `status`" in _skill("pipeline_capabilities")


def test_every_literal_model_gets_its_own_review(tmp_path: Path) -> None:
    """The server cannot see that the user named the slug, so the review is due either way."""
    args = _structured_llm_args(tmp_path)
    options = args["nodes"][0]["options"]
    del options["deployment_name"], options["endpoint"]
    options |= {"provider": "openrouter", "model": "openai/gpt-5-mini"}
    candidate = _propose(args, tmp_path)
    assert candidate.acceptable, candidate.result.validation.errors
    pending = pending_execution_interpretation_sites(candidate.result.updated_state)
    assert ("llm_model_choice", "llm_model_choice:classify") in {(site.kind.value, site.user_term) for site in pending}


def test_skill_texts_state_the_tool_limits() -> None:
    composer, capabilities = _skill("pipeline_composer"), _skill("pipeline_capabilities")
    # Each line pairs with the behaviour test named beside it.
    for text, taught in (
        # test_interpretation_events_service.py: opted-out reviews resolve without a card.
        (composer, "Opt-out can resolve inline reviews automatically. Prompt files always need user approval."),
        # test_authoring_reconciliation.py::test_unsafe_blob_identity_reports_round_trip_unavailable
        (composer, "(`round_trip_unavailable`): read the step by its id instead"),
        # test_explicit_approval_containment.py: "can no longer be accepted"
        (composer, "accepting is refused: ask the user to reject it, then propose again."),
        # test_request_interpretation_review_tool.py: accepts a named source component.
        (composer, 'or `"source:<name>"` for a named source'),
        (composer, 'use `on_miss: "null"` (that string; a bare `null` means unset'),
        # test_every_literal_model_gets_its_own_review, above.
        (composer, "Call for every `options.model`, including a slug the user named."),
        # test_bounded_state_inspection_large_validation.py
        (capabilities, "(`inspection_response_too_large`) when diagnostics fill the response"),
        (_description("get_pipeline_state"), "or are refused when full diagnostics leave no room"),
    ):
        assert taught in text
    for text in (composer, capabilities, _description("upsert_node")):
        assert "or of a gate's routes re-opens" not in text


def test_a_missed_file_needs_the_quoted_null() -> None:
    def policy(on_miss: str | None) -> str:
        config = {
            "schema": {"mode": "observed"},
            "mode": "select",
            "key_field": "kind",
            "output_field": "note",
            "files": {"one": {"content": "a", "format": "text"}},
            "on_miss": on_miss,
        }
        return FileInjectConfig.from_dict(config, plugin_name="file_inject").effective_on_miss

    assert policy("null") == "null"
    assert policy(None) == "fail"
    guidance = explain_validation_code("file_inject_content_not_uploaded")
    assistance = FileInject.get_agent_assistance(issue_code=None)
    on_miss = FileInjectConfig.model_fields["on_miss"].description
    assert guidance is not None and assistance is not None and on_miss is not None
    default_content = FileInjectContentRefusal(node_name="attach", option_path="default_content", cause="default_content")
    hints = [hint.text for hint in assistance.composer_hints if "on_miss" in hint.text]
    assert len(hints) == 2
    for text in (guidance[1], on_miss, default_content.repair, default_content.repair_for_person, *hints):
        assert '"null" (that string' in text
        assert not re.search(r"(on_miss:?|[Uu]se) null\b", text), text


# --- rejected new components --------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["source", "transform", "sink"])
def test_a_rejected_new_component_is_resent_not_patched(tmp_path: Path, kind: str) -> None:
    args = _structured_llm_args(tmp_path)
    target = {"source": args["source"], "transform": args["nodes"][0], "sink": args["outputs"][0]}[kind]
    accepted = _propose(args, tmp_path)
    assert accepted.acceptable
    target["options"]["no_such_option"] = 1
    refused = _propose(args, tmp_path).result
    assert not refused.success
    assert not (refused.updated_state.sources or refused.updated_state.nodes or refused.updated_state.outputs)
    messages = [error.message for error in refused.validation.errors if f"Invalid options for {kind} '" in error.message]
    assert messages
    explained = execute_tool("explain_validation_error", {"error_text": messages[0]}, _empty_state(), create_catalog_service())
    assert "A rejected new component was not saved, so there is nothing to patch" in explained.data["suggested_fix"]


def test_a_missing_source_is_explained_by_its_code() -> None:
    (error,) = [entry for entry in _empty_state().validate().errors if entry.error_code == "no_source_configured"]
    explained = execute_tool("explain_validation_error", {"error_text": error.message}, _empty_state(), create_catalog_service())
    assert explained.data["error_code"] == "no_source_configured"
    assert "exactly one" not in explained.data["explanation"]
    assert "map of named sources" in explained.data["explanation"]


# --- a query template beside a file-held one ----------------------------------------------------


def test_the_bare_name_repair_works_for_a_query_in_a_real_session(tmp_path: Path) -> None:
    from elspeth.web.composer.tools import build_set_pipeline_candidate
    from tests.unit.web.composer.test_promote_create_blob import _session_engine_with_user_message

    engine, session_id, message_id = _session_engine_with_user_message("Ask")
    context = replace(
        _trained_context(data_dir=tmp_path),
        session_engine=engine,
        session_id=session_id,
        user_message_id=message_id,
        user_message_content="Ask",
    )

    def codes(template: str) -> list[str | None]:
        args = _structured_llm_args(tmp_path)
        options = args["nodes"][0]["options"]
        (query,) = options["queries"]
        query |= {"input_fields": {"body": "text"}, "template": template}
        held = {"inline_blob": {"filename": "ask.txt", "mime_type": "text/plain", "content": "Ask"}}
        options["queries"].append(deepcopy(query) | {"name": "held", "template": held})
        result = build_set_pipeline_candidate(args, _empty_state(), context).result
        return [error.error_code for error in result.validation.errors]

    assert "prompt_template_unbound_variables" in codes("Classify {{ body }}")
    assert "query_template_unbound_row_fields" in codes("Classify {{ row.text }}")  # the source column, not the key
    assert codes("Classify {{ row.body }}") == []
    assert codes("Classify {{ row.source_row.text }}") == []
