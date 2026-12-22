"""Stage-1 twin of the multi-query ``required_input_fields`` column contract (finding #9).

The composer's plugin probes construct ``LLMConfig`` and swallow its rejection
(``_is_config_probe_exception``) so a draft never crashes validation, so the
rule has to be restated in ``CompositionState.validate`` to reach Stage 1. The
message is the plugin layer's, verbatim, so the tool-call surface and a YAML
author see one wording.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.schema import SchemaConfig
from elspeth.plugins.transforms.llm.base import LLMConfig
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
    _validate_multi_query_generated_input_requirements,
)
from elspeth.web.composer.tools.generation import _CLOSED_VALIDATION_ERROR_CODES, explain_validation_code

_CODE = "query_input_columns_undeclared"


@pytest.mark.parametrize("list_form", [False, True])
@pytest.mark.parametrize("overrides", [(), ("second",), ("first", "second")])
def test_multi_query_review_requires_every_query_to_use_node_template(tmp_path: Path, list_form: bool, overrides: tuple[str, ...]) -> None:
    from elspeth.web.composer.tools import build_set_pipeline_candidate
    from tests.unit.web.composer.test_set_pipeline_candidate import _empty_state, _structured_llm_args, _trained_context
    from tests.unit.web.composer.test_set_pipeline_review_finalization import _wire_pending_tone_review

    arguments = _structured_llm_args(tmp_path)
    node = arguments["nodes"][0]
    _wire_pending_tone_review(node)
    queries = {
        name: {"input_fields": {"text": "text"}, **({"template": "Independent prompt"} if name in overrides else {})}
        for name in ("first", "second")
    }
    node["options"]["queries"] = [{"name": name, **query} for name, query in queries.items()] if list_form else queries
    candidate = build_set_pipeline_candidate(arguments, _empty_state(), _trained_context(data_dir=tmp_path))
    if overrides:
        assert not candidate.acceptable
        message = " ".join(error.message for error in candidate.result.validation.errors)
        assert "node-level" in message
        for name in overrides:
            assert repr(name) in message
    else:
        assert candidate.acceptable, candidate.result.to_dict()


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("template", [None, "Own prompt", "", 42])
def test_vague_term_wiring_counts_only_effective_node_templates(structured: bool, template: Any) -> None:
    from elspeth.web.interpretation_state import vague_term_wiring_count

    options = _options(["body"], {"override": {"input_fields": {}, "template": template}}, "{{interpretation:tone}}")
    if structured:
        options["interpretation_requirements"] = [{"id": "tone", "kind": "vague_term", "status": "pending", "user_term": "tone"}]
        options["prompt_template_parts"] = [{"kind": "interpretation_ref", "requirement_id": "tone"}]
    assert vague_term_wiring_count(options, user_term="tone") == (1 if template is None else 0)


def test_review_handoff_refuses_query_that_bypasses_reviewed_slot() -> None:
    from elspeth.web.composer.protocol import ToolArgumentError
    from elspeth.web.composer.tools.sessions import _assert_affected_component
    from elspeth.web.interpretation_state import InterpretationKind
    from tests.unit.web.composer.test_request_interpretation_review_tool import _state_with, _structured_llm_node

    node = _structured_llm_node()
    options = dict(node.options)
    options["queries"] = {"independent": {"input_fields": {"text": "text"}, "template": "Own prompt"}}
    with pytest.raises(ToolArgumentError, match="pending vague_term requirement with no resolvable prompt wiring"):
        _assert_affected_component(_state_with(replace(node, options=options)), node.id, InterpretationKind.VAGUE_TERM, "cool")


def test_query_override_feedback_gives_the_actual_repair(tmp_path: Path) -> None:
    from elspeth.web.composer.pipeline_planner import _allowlisted_candidate_feedback
    from elspeth.web.composer.tools import build_set_pipeline_candidate
    from elspeth.web.composer.tools.generation import build_validation_guidance
    from tests.unit.web.composer.test_set_pipeline_candidate import _empty_state, _structured_llm_args, _trained_context
    from tests.unit.web.composer.test_set_pipeline_review_finalization import _wire_pending_tone_review

    arguments = _structured_llm_args(tmp_path)
    _wire_pending_tone_review(arguments["nodes"][0])
    candidate = build_set_pipeline_candidate(arguments, _empty_state(), _trained_context(data_dir=tmp_path))
    assert not candidate.acceptable
    (entry,) = _allowlisted_candidate_feedback(candidate.result)["validation"]["errors"]
    assert entry["error_code"] == "vague_term_query_override"
    assert "own template" in entry["explanation"]
    assert "Keep per-query templates off this node: remove any it has" in entry["suggested_fix"]
    assert "queries all use the node-level template" in entry["suggested_fix"]
    assert "the repair is wiring" not in str(entry)
    guidance = build_validation_guidance(error.error_code for error in candidate.result.validation.errors)
    assert guidance is not None
    assert "vague_term_query_override" in str(guidance)
    assert "vague_term_unwired" not in str(guidance)
    assert "the repair is wiring" not in str(guidance)


@pytest.mark.parametrize("door", ["upsert_node", "splice_transform", "patch_node_options"])
def test_query_override_code_at_each_node_mutation_door(tmp_path: Path, door: str) -> None:
    from tests.unit.web.composer.test_set_pipeline_candidate import _structured_llm_args
    from tests.unit.web.composer.test_set_pipeline_review_finalization import _wire_pending_tone_review
    from tests.unit.web.composer.tools.test_interpretation_requirement_admission import _catalog, _node_writer_result

    node = _structured_llm_args(tmp_path)["nodes"][0]
    node["id"] = {"upsert_node": "candidate", "splice_transform": "inserted", "patch_node_options": "existing"}[door]
    _wire_pending_tone_review(node)
    options = dict(node["options"])
    requirements = options.pop("interpretation_requirements")
    result, state = _node_writer_result(door, "llm", requirements, catalog=_catalog(), extra_options=options)

    assert not result.success
    assert result.updated_state == state
    codes = [error.error_code for error in result.validation.errors]
    assert "vague_term_query_override" in codes
    assert "interpretation_review_contract_unsatisfied" not in codes
    assert "vague_term_unwired" not in codes


def _prompt_file() -> dict[str, str]:
    return {"blob_ref": "00000000-0000-0000-0000-000000000001", "mode": "inline_content", "sha256": "0" * 64}


@pytest.mark.parametrize("list_form", [False, True])
def test_file_backed_queries_preserve_contract_validation_without_a_root_fallback(list_form: bool) -> None:
    queries = {
        name: {"input_fields": {"text": "body"}, "template": _prompt_file()}
        for name in ("first", "second", "third", "fourth", "fifth", "sixth")
    }
    options = _options(["body"], queries)
    options.pop("prompt_template")
    options["system_prompt"] = _prompt_file()
    if list_form:
        options["queries"] = [{"name": name, **entry} for name, entry in queries.items()]
    state = _state(options)
    result = state.validate()
    assert result.is_valid, result.errors
    assert deep_thaw(state.nodes[0].options) == options
    assert "prompt_template" not in state.nodes[0].options


@pytest.mark.parametrize("defect", ["malformed_hash", "wrong_mode", "input_fields", "output_fields", "extra_key"])
def test_deferred_query_templates_do_not_hide_malformed_siblings(defect: str) -> None:
    query: dict[str, Any] = {"input_fields": {"text": "body"}, "template": _prompt_file()}
    if defect == "malformed_hash":
        query["template"]["sha256"] = "invalid"
    elif defect == "wrong_mode":
        query["template"]["mode"] = "bind_source"
    elif defect == "input_fields":
        query["input_fields"] = {"text": ["body"]}
    elif defect == "output_fields":
        query["output_fields"] = [{"suffix": "answer", "type": "not-a-type"}]
    else:
        query["unknown_option"] = True
    errors = _validate_multi_query_generated_input_requirements(_state(_options(["body"], {"classify": query})).nodes[0])
    assert any(entry.error_code == "plugin_options_invalid" for entry in errors)


@pytest.mark.parametrize("consumer", ["required", "alias", "schema", "image"])
def test_deferred_query_templates_still_reject_generated_input_conflicts(consumer: str) -> None:
    query: dict[str, Any] = {
        "input_fields": {"text": "body"},
        "template": _prompt_file(),
        "output_fields": [{"suffix": "answer", "type": "string"}],
    }
    options = _options(["body"], {"classify": query})
    options["prompt_template"] = _prompt_file()
    if consumer == "required":
        options["required_input_fields"].append("classify_answer")
    elif consumer == "alias":
        query["input_fields"] = {"text": "classify_answer"}
    elif consumer == "schema":
        options["schema"]["required_fields"] = ["classify_answer"]
    else:
        options["image_inputs"] = [{"field": "classify_answer", "format": "png"}]
    errors = _validate_multi_query_generated_input_requirements(_state(options).nodes[0])
    assert any(entry.error_code == "query_generated_fields_required" for entry in errors)


def test_file_backed_ordered_queries_keep_prior_output_and_forward_reference_checks() -> None:
    from tests.unit.plugins.llm.test_ordered_query_contract import ordered_options

    options = ordered_options()
    options["prompt_template"] = _prompt_file()
    for query in options["queries"]:
        query["template"] = _prompt_file()
    result = _state(options).validate()
    assert not [
        entry for entry in result.errors if entry.error_code in {_CODE, "query_generated_fields_required", "plugin_options_invalid"}
    ]
    options["queries"][0]["input_fields"] = {"text": "assess_answer"}
    errors = _validate_multi_query_generated_input_requirements(_state(options).nodes[0])
    assert any(entry.error_code == "plugin_options_invalid" for entry in errors)


def test_materialized_query_text_is_checked_after_deferred_authoring_validation() -> None:
    query = {"input_fields": {"text": "body"}, "template": _prompt_file()}
    options = _options(["body"], {"classify": query})
    assert _validate_multi_query_generated_input_requirements(_state(options).nodes[0]) == ()
    with pytest.raises(ValidationError):
        LLMConfig.model_validate(options)
    query["template"] = "{{ row.source_row.classify_llm_response }}"
    errors = _validate_multi_query_generated_input_requirements(_state(options).nodes[0])
    assert any(entry.error_code == "query_generated_fields_required" for entry in errors)
    with pytest.raises(ValidationError):
        LLMConfig.model_validate(options)


@pytest.mark.parametrize("list_form", [False, True])
@pytest.mark.parametrize("fallback_used", [False, True])
def test_file_override_does_not_inherit_an_unused_root_template(list_form: bool, fallback_used: bool) -> None:
    queries = {"first": {"input_fields": {"text": "body"}, "template": _prompt_file()}}
    if fallback_used:
        queries["second"] = {"input_fields": {"text": "body"}}
    options = _options(["body"], queries, template="{{ row.source_row.first_llm_response }}")
    if list_form:
        options["queries"] = [{"name": name, **entry} for name, entry in queries.items()]
    errors = _validate_multi_query_generated_input_requirements(_state(options).nodes[0])
    assert bool(errors) == fallback_used
    assert all(entry.error_code == "query_generated_fields_required" for entry in errors)


def test_ordered_prior_binding_is_admitted_by_stage_one() -> None:
    from tests.unit.plugins.llm.test_ordered_query_contract import ordered_options

    result = _state(ordered_options()).validate()
    assert not [
        entry for entry in result.errors if entry.error_code in {_CODE, "query_generated_fields_required", "plugin_options_invalid"}
    ]


@pytest.mark.parametrize("prefix", ["", "published"])
def test_renamed_ordered_binding_is_shared_by_composer_and_runtime(prefix: str) -> None:
    from tests.unit.plugins.llm.test_ordered_query_contract import ordered_options

    options = ordered_options()
    options["queries"][0]["structured_output_prefix"] = prefix
    options["queries"][1]["input_fields"]["score"] = f"{prefix}_score" if prefix else "score"
    LLMConfig.model_validate(options)
    assert _validate_multi_query_generated_input_requirements(_state(options).nodes[0]) == ()


@pytest.mark.parametrize("override", [False, True], ids=["default-stem", "explicit-stem"])
def test_upstream_collision_refusal_matches_plugin_for_every_stem(override: bool) -> None:
    options = _options(
        ["body"],
        {
            "first": {
                "input_fields": {"text": "body"},
                "template": "{{ row.text }}",
                "output_fields": [{"suffix": "detail_llm_response", "type": "string"}],
            },
            "first_detail": {"input_fields": {"text": "body"}, "template": "{{ row.text }}"},
        },
    )
    if override:
        options["queries"]["first"]["structured_output_prefix"] = "first"
    with pytest.raises(ValidationError, match="collision") as exc:
        LLMConfig.model_validate(options)
    errors = _validate_multi_query_generated_input_requirements(_state(options).nodes[0])
    assert len(errors) == 1 and errors[0].message in str(exc.value)
    assert errors[0].error_code == "plugin_options_invalid"


def test_ordered_forward_binding_is_refused_by_stage_one_with_plugin_message() -> None:
    from tests.unit.plugins.llm.test_ordered_query_contract import ordered_options

    options = ordered_options()
    options["queries"][0]["input_fields"] = {"text": "assess_answer"}
    result = _state(options).validate()
    with pytest.raises(ValidationError) as exc:
        LLMConfig.model_validate(options)
    assert any(entry.message in str(exc.value) for entry in result.errors)


def test_ordered_malformed_options_do_not_echo_authored_values() -> None:
    from tests.unit.plugins.llm.test_ordered_query_contract import ordered_options

    options = ordered_options()
    options["queries"][0]["input_fields"] = {"text": ["private-authored-marker"]}
    errors = _validate_multi_query_generated_input_requirements(_state(options).nodes[0])
    assert errors
    assert all("private-authored-marker" not in entry.message for entry in errors)


@pytest.mark.parametrize("list_form", [False, True])
@pytest.mark.parametrize("consumer", ["required", "alias", "source_row", "schema", "image", "image_format"])
def test_generated_input_conflict_has_same_stage_one_and_plugin_message(list_form: bool, consumer: str) -> None:
    query = {"input_fields": {"text": "body"}, "template": "{{ row.text }}", "output_fields": [{"suffix": "answer", "type": "string"}]}
    options = _options([], {"classify": query})
    if consumer == "required":
        options["required_input_fields"] = ["body", "classify_answer"]
    elif consumer == "alias":
        query["input_fields"] = {"text": "classify_answer"}
    elif consumer == "source_row":
        query["template"] = "{{ row.source_row.classify_answer }}"
    elif consumer == "schema":
        options["schema"]["required_fields"] = ["classify_answer"]
    elif consumer == "image":
        options["image_inputs"] = [{"field": "classify_answer", "format": "png"}]
    else:
        options["image_inputs"] = [{"field": "photo", "format_field": "classify_answer"}]
    if list_form:
        options["queries"] = [{"name": "classify", **query}]
    result = _state(options).validate()
    assert not result.is_valid
    (entry,) = [entry for entry in result.errors if entry.error_code == "query_generated_fields_required"]
    assert entry.component == "node:classify"
    assert entry.severity == "high"
    with pytest.raises(ValidationError) as exc:
        LLMConfig.model_validate(options)
    assert entry.message in str(exc.value)


def test_generated_input_code_has_direct_guidance() -> None:
    assert "query_generated_fields_required" in _CLOSED_VALIDATION_ERROR_CODES
    guidance = explain_validation_code("query_generated_fields_required")
    assert guidance is not None
    explanation, fix = guidance
    assert "generated" in explanation
    assert "downstream" in fix
    assert "distinct output names" in fix


@pytest.mark.parametrize("queries", ["invalid", {"classify": {"input_fields": ["body"]}}, [{"input_fields": {"text": "body"}}]])
def test_generated_guard_malformed_queries_are_plugin_option_rejections(queries: Any) -> None:
    result = _state(_options([], queries)).validate()
    assert not result.is_valid
    assert any(entry.error_code == "plugin_options_invalid" for entry in result.errors)
    assert not any(entry.error_code == "query_generated_fields_required" for entry in result.errors)


def test_generated_guard_does_not_parse_other_plugins_queries_options() -> None:
    node = replace(_state(_options([], "plugin-specific-query-shape")).nodes[0], plugin="passthrough")
    assert _validate_multi_query_generated_input_requirements(node) == ()


def test_generated_guard_mapping_key_overrides_redundant_name_like_plugin() -> None:
    options = _options(["body"], {"classify": {"name": 123, "input_fields": {"text": "body"}, "template": "{{ row.text }}"}})
    assert LLMConfig.model_validate(options).queries is not None
    result = _state(options).validate()
    assert result.is_valid, result.errors


@pytest.mark.parametrize("field", ["classify_reply", "classify_reply_usage", "classify_reply_model"])
def test_generated_guard_covers_custom_response_operational_fields(field: str) -> None:
    options = _options(["body", field], {"classify": {"input_fields": {"text": "body"}, "template": "{{ row.text }}"}})
    options["response_field"] = "reply"
    result = _state(options).validate()
    (entry,) = [entry for entry in result.errors if entry.error_code == "query_generated_fields_required"]
    assert field in entry.message
    assert entry.message in _plugin_message(options)


@pytest.mark.parametrize("required", [["body", "title"], []])
def test_generated_guard_accepts_two_upstream_only_queries_and_extra_presence(required: list[str]) -> None:
    options = _options(
        required,
        {
            name: {
                "input_fields": {"answer": "body"},
                "template": "{{ row.answer }}",
                "output_fields": [{"suffix": "answer", "type": "string"}],
            }
            for name in ("good_colour_pair", "approximate_hex")
        },
    )
    options.pop("prompt_template")
    result = _state(options).validate()
    assert result.is_valid, result.errors
    assert LLMConfig.model_validate(options).required_input_fields == required


def test_generated_input_conflict_reaches_stage_one_with_plugin_message() -> None:
    options = _options(
        ["body", "classify_answer"],
        {
            "classify": {
                "input_fields": {"text": "body"},
                "template": "{{ row.text }}",
                "output_fields": [{"suffix": "answer", "type": "string"}],
            }
        },
    )
    result = _state(options).validate()
    (entry,) = [error for error in result.errors if error.error_code == "query_generated_fields_required"]
    assert entry.component == "node:classify"
    assert entry.message in _plugin_message(options)
    assert "query_generated_fields_required" in _CLOSED_VALIDATION_ERROR_CODES
    guidance = explain_validation_code("query_generated_fields_required")
    assert guidance is not None
    assert "downstream" in guidance[1]


def _options(required: list[str] | None, queries: Any, template: str = "Classify") -> dict[str, Any]:
    options: dict[str, Any] = {
        "provider": "azure",
        "system_prompt": "You classify documents. Reply with one category label.",
        "prompt_template": template,
        "schema": {"mode": "observed"},
        "queries": queries,
    }
    if required is not None:
        options["required_input_fields"] = required
    return options


def _state(options: dict[str, Any]) -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={"path": "/tmp/x.csv", "schema": {"mode": "fixed", "fields": ["body: str", "title: str"]}},
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="classify",
                node_type="transform",
                plugin="llm",
                input="rows",
                on_success="out",
                on_error="discard",
                options=options,
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(
            OutputSpec(
                name="out", plugin="json", options={"path": "/tmp/o.json", "schema": {"mode": "observed"}}, on_write_failure="discard"
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _plugin_message(options: dict[str, Any]) -> str:
    kwargs = {key: value for key, value in options.items() if key != "schema"}
    with pytest.raises(ValidationError) as exc_info:
        LLMConfig(schema_config=SchemaConfig.from_dict({"mode": "observed"}), **kwargs)
    return str(exc_info.value)


def _coded(state: CompositionState) -> list[Any]:
    return [entry for entry in state.validate().errors if entry.error_code == _CODE]


def test_query_column_outside_declaration_is_a_stage_one_error_with_the_plugin_message() -> None:
    options = _options(["title"], {"classify": {"input_fields": {"text": "missing_col"}, "template": "Classify {{ row.text }}"}})
    result = _state(options).validate()
    assert not result.is_valid
    (entry,) = [entry for entry in result.errors if entry.error_code == _CODE]
    assert entry.component == "node:classify"
    assert entry.severity == "high"
    assert "Query 'classify' reads row column 'missing_col'" in entry.message
    assert entry.message in _plugin_message(options)


def test_source_row_column_outside_declaration_is_reported() -> None:
    options = _options(["body"], {"classify": {"input_fields": {"text": "body"}, "template": "{{ row.text }} {{ row.source_row.title }}"}})
    (entry,) = _coded(_state(options))
    assert "reads row column 'title'" in entry.message
    assert entry.message in _plugin_message(options)


def test_list_form_queries_and_node_level_fallback_template_are_read() -> None:
    options = _options(
        ["body"],
        [{"name": "classify", "input_fields": {"text": "body"}}],
        template="{{ row.text }} {{ row.source_row['title'] }}",
    )
    (entry,) = _coded(_state(options))
    assert "reads row column 'title'" in entry.message


@pytest.mark.parametrize(
    "form",
    [
        pytest.param("{{ row.source_row | attr('title') }}", id="attr"),
        pytest.param("{{ [row.source_row] | map(attribute='title') | list }}", id="map-attribute"),
        pytest.param("{{ [row.source_row] | selectattr('title') | list }}", id="selectattr"),
        pytest.param("{{ [row.source_row] | groupby('title') | list }}", id="groupby"),
    ],
)
def test_a_source_row_column_read_through_a_filter_is_reported(form: str) -> None:
    """The column analysis is the shared ``multi_query_source_row_columns`` (review-G3-template-api-r2 F2)."""
    options = _options(["body"], {"classify": {"input_fields": {"text": "body"}, "template": "{{ row.text }} " + form}})
    (entry,) = _coded(_state(options))
    assert "reads row column 'title'" in entry.message
    assert entry.message in _plugin_message(options)


@pytest.mark.parametrize(
    "form",
    [
        pytest.param("{{ row.source_row.get('body', '').upper() }}", id="get-with-default"),
        pytest.param("{{ row.source_row.get('body').upper() }}", id="get"),
    ],
)
def test_a_method_on_a_source_row_value_is_not_an_unbound_query_variable(form: str) -> None:
    """The binding twin reads the shared ``multi_query_context_names`` (review-G3-template-api-r3 F4)."""
    options = _options(["body"], {"classify": {"input_fields": {"text": "body"}, "template": "{{ row.text }} " + form}})
    result = _state(options).validate()
    assert [entry for entry in result.errors if entry.error_code == "query_template_unbound_row_fields"] == []
    kwargs = {key: value for key, value in options.items() if key != "schema"}
    LLMConfig(schema_config=SchemaConfig.from_dict({"mode": "observed"}), **kwargs)


def test_subscripted_source_row_column_outside_declaration_is_reported() -> None:
    options = _options(
        ["body"], {"classify": {"input_fields": {"text": "body"}, "template": "{{ row.text }} {{ row['source_row']['title'] }}"}}
    )
    (entry,) = _coded(_state(options))
    assert "reads row column 'title'" in entry.message
    assert entry.message in _plugin_message(options)


def test_a_source_row_read_of_an_image_column_is_refused_on_both_surfaces() -> None:
    """``row.source_row`` holds only ``required_input_fields`` (ADR-051): an ``image_inputs`` column is not in it."""
    options = _options(
        ["body"], {"describe": {"input_fields": {"text": "body"}, "template": "{{ row.text }} {{ row.source_row.photo_mime }}"}}
    )
    options["image_inputs"] = [{"field": "photo", "format_field": "photo_mime"}]
    (entry,) = _coded(_state(options))
    assert "Query 'describe' reads row column 'photo_mime'" in entry.message
    assert entry.message in _plugin_message(options)


def test_image_input_columns_cover_query_input_fields() -> None:
    """``image_inputs`` field and format_field cover ``input_fields`` values, as ``LLMConfig.declared_input_fields`` counts them."""
    options = _options(
        ["body"],
        {
            "describe": {
                "input_fields": {"text": "body", "picture": "photo", "mime": "photo_mime"},
                "template": "{{ row.text }} {{ row.picture }} {{ row.mime }}",
            }
        },
    )
    options["image_inputs"] = [{"field": "photo", "format_field": "photo_mime"}]
    assert _coded(_state(options)) == []
    plugin_kwargs = {key: value for key, value in options.items() if key != "schema"}
    assert LLMConfig(schema_config=SchemaConfig.from_dict({"mode": "observed"}), **plugin_kwargs).declared_input_fields == frozenset(
        {"body", "photo", "photo_mime"}
    )


def test_covered_columns_and_opt_out_raise_nothing() -> None:
    covered = _options(
        ["body", "title"], {"classify": {"input_fields": {"text": "body"}, "template": "{{ row.text }} {{ row.source_row.title }}"}}
    )
    assert not _coded(_state(covered))
    assert _state(covered).validate().is_valid
    opt_out = _options([], {"classify": {"input_fields": {"text": "missing_col"}, "template": "{{ row.text }}"}})
    assert not _coded(_state(opt_out))


@pytest.mark.parametrize(
    ("queries", "expected_column"),
    [
        ("not-a-mapping", None),
        ({"classify": "not-an-entry"}, None),
        ({"classify": {"input_fields": ["body"]}}, None),
        ({"classify": {"input_fields": {"text": 7}, "template": "{{ row.text }}"}}, None),
        # An unparseable template contributes no source_row columns, but the
        # input_fields values need no template and are still checked.
        ({"classify": {"input_fields": {"text": "body"}, "template": "{% if %}"}}, "body"),
    ],
)
def test_malformed_shapes_never_raise_and_skip_only_the_malformed_piece(queries: Any, expected_column: str | None) -> None:
    coded = _coded(_state(_options(["title"], queries)))
    if expected_column is None:
        assert coded == []
    else:
        (entry,) = coded
        assert f"reads row column '{expected_column}'" in entry.message


def test_applying_the_plugin_suggestion_clears_the_contract_errors() -> None:
    """Finding #10 end to end: the repair's list validates at Stage 1."""
    queries = {"classify": {"input_fields": {"text": "body"}, "template": "Classify {{ row.text }} {{ row.source_row.title }}"}}
    message = _plugin_message(_options(None, queries))
    assert 'options.required_input_fields: ["body", "title"]  # Require these fields' in message
    result = _state(_options(["body", "title"], queries)).validate()
    assert result.is_valid, result.errors


def test_code_is_closed_and_resolves_to_its_own_guidance() -> None:
    assert _CODE in _CLOSED_VALIDATION_ERROR_CODES
    guidance = explain_validation_code(_CODE)
    assert guidance is not None
    explanation, fix = guidance
    assert "input_fields" in explanation and "required_input_fields" in explanation
    assert "input_fields" in fix and "source_row" in fix
    for sibling in ("query_template_unbound_row_fields", "prompt_template_undeclared_row_fields", "schema_contract_violation"):
        assert guidance != explain_validation_code(sibling)
