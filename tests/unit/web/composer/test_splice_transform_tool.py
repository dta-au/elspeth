"""Atomic direct-path transform insertion contracts."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace

import pytest
from pydantic import TypeAdapter

from elspeth.config_loading import load_settings_from_yaml_string
from elspeth.contracts import NodeType
from elspeth.core.config import RuntimeNodeName
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.redaction import MANIFEST, SpliceTransformArgumentsModel, redact_tool_call_arguments
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import CompositionState, EdgeSpec, NodeSpec, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools._common import ToolContext, _prevalidate_transform_for_context
from elspeth.web.composer.tools._dispatch import get_tool_definitions
from elspeth.web.composer.yaml_generator import generate_public_yaml
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, PROMPT_TEMPLATE_PARTS_KEY, stored_decision_review_refs
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.composer_tool_calls import call_declared_tool
from tests.helpers.tool_calls import execute_tool


def _node(
    node_id: str,
    *,
    input_name: str,
    output_name: str,
    node_type: NodeType = "transform",
    on_error: str | None = "discard",
    plugin: str | None = "passthrough",
) -> NodeSpec:
    return NodeSpec(
        id=node_id,
        node_type=node_type,
        plugin=plugin,
        input=input_name,
        on_success=output_name,
        on_error=on_error,
        options={"schema": {"mode": "observed"}},
        condition=None,
        routes=None,
        fork_to=None,
        branches=None,
        policy=None,
        merge=None,
    )


def _state() -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={"path": "rows.csv", "schema": {"mode": "flexible", "fields": ["text: str"]}},
            on_validation_failure="discard",
        ),
        nodes=(
            _node("before", input_name="rows", output_name="middle"),
            _node("after", input_name="middle", output_name="result"),
        ),
        edges=(
            EdgeSpec(id="source-before", from_node="source", to_node="before", edge_type="on_success", label=None),
            EdgeSpec(id="before-after", from_node="before", to_node="after", edge_type="on_success", label=None),
            EdgeSpec(id="after-output", from_node="after", to_node="result", edge_type="on_success", label=None),
        ),
        outputs=(
            OutputSpec(
                name="result",
                plugin="json",
                options={
                    "path": "out.jsonl",
                    "schema": {"mode": "observed"},
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=4,
    )


def _context() -> ToolContext:
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return ToolContext(
        catalog=PolicyCatalogView.for_trained_operator(catalog, snapshot),
        plugin_snapshot=snapshot,
    )


def _arguments(*, options: dict[str, object] | None = None) -> dict[str, object]:
    return {
        "predecessor_id": "before",
        "successor_id": "after",
        "node": {
            "id": "inserted",
            "plugin": "passthrough",
            "options": options or {"schema": {"mode": "observed"}},
            "on_error": "discard",
        },
    }


def test_splice_transform_is_declared_through_the_public_registry() -> None:
    definitions = {definition["name"]: definition for definition in get_tool_definitions()}

    assert "splice_transform" in definitions
    assert definitions["splice_transform"]["parameters"]["required"] == [
        "predecessor_id",
        "successor_id",
        "node",
    ]


def test_splice_transform_public_node_id_schema_matches_runtime_contract() -> None:
    definitions = {definition["name"]: definition for definition in get_tool_definitions()}
    node_id_schema = definitions["splice_transform"]["parameters"]["properties"]["node"]["properties"]["id"]
    runtime_schema = TypeAdapter(RuntimeNodeName).json_schema()

    assert runtime_schema == {
        "maxLength": 38,
        "minLength": 1,
        "pattern": r"^[a-zA-Z][a-zA-Z0-9_-]*$",
        "type": "string",
    }
    assert {key: node_id_schema[key] for key in runtime_schema} == runtime_schema


def test_splice_transform_public_dispatch_rejects_llm_runtime_hash_atomically() -> None:
    state = _state()
    arguments = _arguments(
        options={
            "provider": "openrouter",
            "model": "openai/gpt-4o",
            "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
            "prompt_template": "Summarise {{ row.text }}.",
            "required_input_fields": ["text"],
            "approved_prompt_artifact_hash": None,
            "schema": {"mode": "observed"},
        }
    )
    arguments["node"]["plugin"] = "llm"  # type: ignore[index]

    context = _context()
    result = execute_tool(
        "splice_transform",
        arguments,
        state,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
    )

    assert result.success is False
    assert result.updated_state is state
    assert result.data is None
    assert "approved_prompt_artifact_hash" in result.validation.errors[0].message
    assert "retry splice_transform" in result.validation.errors[0].message


def test_splice_transform_public_dispatch_rejects_resolver_owned_review_atomically() -> None:
    state = _state()
    arguments = _arguments(
        options={
            "provider": "openrouter",
            "model": "openai/gpt-4o",
            "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
            "prompt_template": "Summarise {{ row.text }}.",
            "required_input_fields": ["text"],
            INTERPRETATION_REQUIREMENTS_KEY: [
                {
                    "kind": "llm_prompt_template",
                    "user_term": "llm_prompt_template:inserted",
                    "draft": "Summarise {{ row.text }}.",
                    "status": "resolved",
                }
            ],
            "schema": {"mode": "observed"},
        }
    )
    arguments["node"]["plugin"] = "llm"  # type: ignore[index]
    context = _context()

    result = execute_tool(
        "splice_transform",
        arguments,
        state,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
    )

    assert result.success is False
    assert result.updated_state is state
    assert result.data is None
    assert INTERPRETATION_REQUIREMENTS_KEY in result.validation.errors[0].message
    assert "retry splice_transform" in result.validation.errors[0].message
    assert "request_interpretation_review" in result.validation.errors[0].message
    assert "resolve_interpretation_event" not in result.validation.errors[0].message


def test_splice_transform_manifest_is_type_driven() -> None:
    entry = MANIFEST["splice_transform"]

    assert entry.argument_model is SpliceTransformArgumentsModel
    assert entry.policy is None


def test_splice_transform_inserts_once_with_canonical_node_and_edge_order() -> None:
    state = _state()

    result = call_declared_tool("splice_transform", _arguments(), state, _context())

    assert result.success, result.data
    assert result.updated_state.version == state.version + 1
    assert [node.id for node in result.updated_state.nodes] == ["before", "inserted", "after"]
    assert [(edge.id, edge.from_node, edge.to_node) for edge in result.updated_state.edges] == [
        ("source-before", "source", "before"),
        ("before-after", "before", "inserted"),
        ("before-after__splice__inserted", "inserted", "after"),
        ("after-output", "after", "result"),
    ]
    inserted = result.updated_state.nodes[1]
    successor = result.updated_state.nodes[2]
    assert inserted.input == "middle"
    assert inserted.on_success == "inserted_out"
    assert successor.input == "inserted_out"
    assert result.data["already_applied"] is False


def test_splice_transform_supports_a_source_predecessor() -> None:
    state = _state()
    arguments = {
        **_arguments(),
        "predecessor_id": "source",
        "successor_id": "before",
    }

    result = call_declared_tool("splice_transform", arguments, state, _context())

    assert result.success, result.data
    assert [node.id for node in result.updated_state.nodes] == ["inserted", "before", "after"]
    assert [(edge.id, edge.from_node, edge.to_node) for edge in result.updated_state.edges] == [
        ("source-before", "source", "inserted"),
        ("source-before__splice__inserted", "inserted", "before"),
        ("before-after", "before", "after"),
        ("after-output", "after", "result"),
    ]
    assert result.updated_state.sources["source"].on_success == "rows"
    assert result.updated_state.nodes[0].input == "rows"
    assert result.updated_state.nodes[1].input == "inserted_out"


@pytest.mark.parametrize(("predecessor_id", "successor_id"), (("source", "before"), ("before", "after")))
def test_splice_transform_without_visual_edges_preserves_logical_path_and_replays(predecessor_id: str, successor_id: str) -> None:
    state = replace(_state(), edges=())
    arguments = {**_arguments(), "predecessor_id": predecessor_id, "successor_id": successor_id}
    context = _context()

    result = execute_tool("splice_transform", arguments, state, context.catalog, plugin_snapshot=context.plugin_snapshot)

    assert result.success, result.validation.errors
    updated = result.updated_state
    assert updated.version == state.version + 1
    assert updated.edges == ()
    expected_order = ["inserted", "before", "after"] if predecessor_id == "source" else ["before", "inserted", "after"]
    assert [node.id for node in updated.nodes] == expected_order
    inserted = next(node for node in updated.nodes if node.id == "inserted")
    successor = next(node for node in updated.nodes if node.id == successor_id)
    assert inserted.input == ("rows" if predecessor_id == "source" else "middle")
    assert inserted.on_success == successor.input == "inserted_out"
    assert result.validation.is_valid
    assert result.data["already_applied"] is False
    assert "replaced_edge_id" not in result.data
    assert "new_edge_id" not in result.data

    replay = execute_tool("splice_transform", arguments, updated, context.catalog, plugin_snapshot=context.plugin_snapshot)

    assert replay.success, replay.validation.errors
    assert replay.updated_state is updated
    assert replay.data["already_applied"] is True
    divergent = {
        **arguments,
        "node": {
            **_arguments()["node"],
            "options": {"schema": {"mode": "observed"}, "required_input_fields": ["text"]},
        },
    }
    rejected = execute_tool("splice_transform", divergent, updated, context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert not rejected.success
    assert rejected.validation.errors[0].error_code == "splice_replay_conflict"
    assert rejected.updated_state is updated


@pytest.mark.parametrize("ambiguity", ("multiple-consumers", "sink-connection", "error-route", "fork"))
def test_splice_transform_without_visual_edges_retains_logical_guards(ambiguity: str) -> None:
    state = replace(_state(), edges=())
    before, after = state.nodes
    if ambiguity == "multiple-consumers":
        state = replace(state, nodes=(*state.nodes, _node("other", input_name="middle", output_name="other_out")))
    elif ambiguity == "sink-connection":
        state = replace(state, outputs=(*state.outputs, replace(state.outputs[0], name="middle")))
    elif ambiguity == "error-route":
        state = replace(state, nodes=(replace(before, on_error="failure"), after))
    else:
        state = replace(state, nodes=(replace(before, fork_to=("result",)), after))

    result = call_declared_tool("splice_transform", _arguments(), state, _context())

    assert not result.success
    assert result.validation.errors[0].error_code == "splice_topology_unsupported"
    assert result.updated_state is state


def test_splice_transform_identical_review_staged_replay_is_same_object() -> None:
    state = _state()
    arguments = {
        **_arguments(),
        "node": {
            "id": "inserted",
            "plugin": "llm",
            "options": {
                "provider": "openrouter",
                "model": "openai/gpt-4o",
                "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                "system_prompt": "You summarise text. Reply with the summary only.",
                "prompt_template": "Summarise {{ row.text }}.",
                "required_input_fields": ["text"],
                "schema": {"mode": "observed"},
            },
            "on_error": "discard",
        },
    }

    first = call_declared_tool("splice_transform", arguments, state, _context())
    assert first.success, first.data
    staged = first.updated_state.nodes[1].options[INTERPRETATION_REQUIREMENTS_KEY]
    assert staged

    replay = call_declared_tool("splice_transform", arguments, first.updated_state, _context())

    assert replay.success, replay.data
    assert replay.data["already_applied"] is True
    assert replay.updated_state is first.updated_state
    assert replay.updated_state.version == first.updated_state.version


def test_splice_transform_replay_preserves_all_trusted_requirement_ids() -> None:
    state = _state()
    arguments = {
        **_arguments(),
        "node": {
            "id": "inserted",
            "plugin": "llm",
            "options": {
                "provider": "openrouter",
                "model": "openai/gpt-4o",
                "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                "system_prompt": "You summarise text. Reply with the summary only.",
                # The server derives prompt_template from the parts (a pending
                # ref renders as "pending interpretation"); the submitted
                # literal must match the derivation or the replay projection
                # diverges.
                "prompt_template": "Summarise using pending interpretation: {{ row.text }}.",
                "required_input_fields": ["text"],
                "schema": {"mode": "observed"},
                # Wired form: with a vague_term row staged, only a
                # prompt_template_parts interpretation_ref counts as wiring
                # (the ref names the id the server synthesizes for the shell:
                # user_term + ":" + node id).
                PROMPT_TEMPLATE_PARTS_KEY: [
                    {"kind": "text", "text": "Summarise using "},
                    {"kind": "interpretation_ref", "requirement_id": "summary_style:inserted"},
                    {"kind": "text", "text": ": {{ row.text }}."},
                ],
                INTERPRETATION_REQUIREMENTS_KEY: [
                    {
                        "kind": "vague_term",
                        "user_term": "summary_style",
                        "draft": "Use one concise sentence.",
                    }
                ],
            },
            "on_error": "discard",
        },
    }
    first = call_declared_tool("splice_transform", arguments, state, _context())
    assert first.success, first.data
    before, inserted, after = first.updated_state.nodes
    custom_ids = {
        "vague_term": "trusted-authored-review-id",
        "llm_prompt_template": "trusted-prompt-review-id",
        "llm_model_choice": "trusted-model-review-id",
    }
    trusted_requirements = [
        {
            **requirement,
            "id": custom_ids[requirement["kind"]],
        }
        for requirement in inserted.options[INTERPRETATION_REQUIREMENTS_KEY]
    ]
    # A coherent trusted-id rewrite also rewrites the prompt_template_parts
    # interpretation_ref that names the vague_term row: rows and refs move
    # together, or the wired review would dangle.
    trusted_parts = [
        {**part, "requirement_id": custom_ids["vague_term"]} if part.get("kind") == "interpretation_ref" else dict(part)
        for part in inserted.options[PROMPT_TEMPLATE_PARTS_KEY]
    ]
    retained = replace(
        first.updated_state,
        nodes=(
            before,
            replace(
                inserted,
                options={
                    **inserted.options,
                    INTERPRETATION_REQUIREMENTS_KEY: trusted_requirements,
                    PROMPT_TEMPLATE_PARTS_KEY: trusted_parts,
                },
            ),
            after,
        ),
    )

    # The realistic replay payload is the server's own round-trip
    # (get_pipeline_state), whose parts carry the trusted ref verbatim; row
    # shells stay id-free and recover the trusted id via authored-id
    # continuity against the existing node.
    replay_arguments = {
        **arguments,
        "node": {
            **arguments["node"],
            "options": {
                **arguments["node"]["options"],
                PROMPT_TEMPLATE_PARTS_KEY: trusted_parts,
            },
        },
    }

    replay = call_declared_tool("splice_transform", replay_arguments, retained, _context())

    assert replay.success, replay.data
    assert replay.data["already_applied"] is True
    assert replay.updated_state is retained
    requirements = replay.updated_state.nodes[1].options[INTERPRETATION_REQUIREMENTS_KEY]
    assert {requirement["kind"]: requirement["id"] for requirement in requirements} == custom_ids


def test_splice_transform_identical_replay_rejects_noncanonical_retained_requirements() -> None:
    state = _state()
    arguments = {
        **_arguments(),
        "node": {
            "id": "inserted",
            "plugin": "llm",
            "options": {
                "provider": "openrouter",
                "model": "openai/gpt-4o",
                "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                "system_prompt": "You summarise text. Reply with the summary only.",
                "prompt_template": "Summarise {{ row.text }}.",
                "required_input_fields": ["text"],
                "schema": {"mode": "observed"},
            },
            "on_error": "discard",
        },
    }
    first = call_declared_tool("splice_transform", arguments, state, _context())
    assert first.success, first.data
    before, inserted, after = first.updated_state.nodes
    compact_requirements = [
        {
            field: requirement[field]
            for field in (
                "id",
                "kind",
                "user_term",
                "status",
                "draft",
            )
        }
        for requirement in inserted.options[INTERPRETATION_REQUIREMENTS_KEY]
    ]
    # A compact row is refused when opening the stored graph, before replay.
    compact = replace(inserted, options={**inserted.options, INTERPRETATION_REQUIREMENTS_KEY: compact_requirements})
    with pytest.raises(ValueError, match="Malformed stored interpretation review"):
        stored_decision_review_refs(compact, component_id=inserted.id)

    # Keep the same projection but give pending rows an event. The reader
    # admits the complete fields, so replay must check their consistency.
    inconsistent = [{**row, "event_id": "unexpected"} for row in inserted.options[INTERPRETATION_REQUIREMENTS_KEY]]
    retained = replace(
        first.updated_state,
        nodes=(
            before,
            replace(
                inserted,
                options={
                    **inserted.options,
                    INTERPRETATION_REQUIREMENTS_KEY: inconsistent,
                },
            ),
            after,
        ),
    )

    replay = call_declared_tool("splice_transform", arguments, retained, _context())

    assert not replay.success
    assert replay.validation.errors[0].error_code == "interpretation_requirements_invalid"
    assert replay.updated_state is retained
    assert replay.updated_state.version == retained.version


def test_splice_repeat_distinguishes_boolean_and_integer_options() -> None:
    context = _context()
    options = {"schema": {"mode": "observed"}, "mapping": {"text": "copy"}, "select_only": False}
    args = _arguments(options=options)
    args["node"]["plugin"] = "field_mapper"
    first = call_declared_tool("splice_transform", args, _state(), context)
    assert first.success
    options["select_only"] = 0
    repeated = call_declared_tool("splice_transform", args, first.updated_state, context)
    assert not repeated.success and repeated.updated_state is first.updated_state
    assert repeated.validation.errors[0].error_code == "splice_replay_conflict"


def test_splice_repeat_distinguishes_nested_boolean_and_integer_options() -> None:
    context = _context()
    fields = {"text": 1}
    args = _arguments(options={"schema": {"mode": "observed"}, "fields": fields, "suffix": ""})
    args["node"]["plugin"] = "truncate"
    first = call_declared_tool("splice_transform", args, _state(), context)
    assert first.success

    fields["text"] = True
    conflict = call_declared_tool("splice_transform", args, first.updated_state, context)
    assert not conflict.success and conflict.updated_state is first.updated_state
    assert conflict.validation.errors[0].error_code == "splice_replay_conflict"

    fields["text"] = 1
    replay = call_declared_tool("splice_transform", args, first.updated_state, context)
    assert replay.success and replay.updated_state is first.updated_state
    assert replay.data["already_applied"] is True


def test_splice_description_retry_uses_the_named_route_from_the_refusal() -> None:
    context = _context()
    state = _state()
    errors = replace(state.outputs[0], name="bad", options={**state.outputs[0].options, "path": "bad.jsonl"})
    state = replace(state, outputs=(*state.outputs, errors))
    args = _arguments()
    args["node"]["on_error"] = "bad"
    first = execute_tool("splice_transform", args, state, context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert first.success

    del args["node"]["on_error"]
    args["node"]["description"] = "Keep the text."
    saved = first.updated_state
    refused = execute_tool("splice_transform", args, saved, context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert not refused.success and refused.updated_state is saved
    error = refused.validation.errors[0]
    assert error.error_code == "splice_replay_conflict"
    assert refused.validation_guidance is not None
    advice = refused.validation_guidance["codes"][error.error_code]["suggested_fix"]
    assert "To change the description, repeat the stored on_error value exactly." in advice
    assert error.message == 'To change the description, repeat the splice with on_error set to "bad".'
    args["node"]["on_error"] = json.loads(error.message.partition("on_error set to ")[2].removesuffix("."))
    retry = execute_tool("splice_transform", args, saved, context.catalog, plugin_snapshot=context.plugin_snapshot)
    assert retry.success and retry.data["already_applied"] is False
    assert retry.updated_state.nodes[1] == replace(saved.nodes[1], description="Keep the text.")


def test_splice_repeat_checks_review_contract_before_applying_description() -> None:
    context = _context()
    args = _arguments()
    first = call_declared_tool("splice_transform", args, _state(), context)
    assert first.success
    before, inserted, after = first.updated_state.nodes
    scrape = replace(before, plugin="web_scrape", options={"content_field": "html"})
    mapper = replace(after, plugin="field_mapper", options={"mapping": {"text": "copy"}, "select_only": True})
    state = replace(first.updated_state, nodes=(scrape, inserted, mapper))
    args["node"]["description"] = "Pass the text through."
    repeat = call_declared_tool("splice_transform", args, state, context)
    assert not repeat.success and repeat.updated_state is state
    assert repeat.validation.errors[0].error_code == "interpretation_review_contract_unsatisfied"


def test_splice_transform_same_id_divergent_retry_is_atomic() -> None:
    context = _context()
    first = call_declared_tool("splice_transform", _arguments(), _state(), context)
    assert first.success
    divergent = _arguments(options={"schema": {"mode": "observed"}, "required_input_fields": ["text"]})
    assert _prevalidate_transform_for_context(context, "passthrough", divergent["node"]["options"]) is None

    replay = call_declared_tool("splice_transform", divergent, first.updated_state, context)

    assert not replay.success
    assert replay.validation.errors[0].error_code == "splice_replay_conflict"
    assert replay.updated_state is first.updated_state
    assert replay.updated_state.version == first.updated_state.version


def test_splice_transform_same_id_noncanonical_topology_retry_is_atomic() -> None:
    first = call_declared_tool("splice_transform", _arguments(), _state(), _context())
    assert first.success
    before, inserted, after = first.updated_state.nodes
    noncanonical = replace(first.updated_state, nodes=(before, after, inserted))

    replay = call_declared_tool("splice_transform", _arguments(), noncanonical, _context())

    assert not replay.success
    assert replay.updated_state is noncanonical
    assert replay.updated_state.version == noncanonical.version


def test_splice_transform_same_id_non_transform_retry_is_atomic() -> None:
    first = call_declared_tool("splice_transform", _arguments(), _state(), _context())
    assert first.success
    before, inserted, after = first.updated_state.nodes
    noncanonical = replace(
        first.updated_state,
        nodes=(before, replace(inserted, node_type="gate", condition="True"), after),
    )

    replay = call_declared_tool("splice_transform", _arguments(), noncanonical, _context())

    assert not replay.success
    assert replay.updated_state is noncanonical
    assert replay.updated_state.version == noncanonical.version


def test_splice_transform_accepts_max_length_runtime_node_id_and_round_trips() -> None:
    max_length_id = "a" * 38
    arguments = {
        **_arguments(),
        "node": {**_arguments()["node"], "id": max_length_id},
    }
    state = _state()
    context = _context()

    result = execute_tool(
        "splice_transform",
        arguments,
        state,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
    )

    assert result.success, result.data
    settings = load_settings_from_yaml_string(generate_public_yaml(result.updated_state), expand_env_vars=False)
    assert settings.transforms[1].name == max_length_id


def test_splice_transform_bounds_derived_edge_identity_with_long_direct_edge_id() -> None:
    state = _state()
    long_direct_edge = replace(state.edges[1], id="e" * 160)
    state = replace(state, edges=(state.edges[0], long_direct_edge, state.edges[2]))

    result = call_declared_tool("splice_transform", _arguments(), state, _context())

    assert result.success, result.data
    assert len(result.data["new_edge_id"]) == 160
    assert result.data["new_edge_id"].endswith("__splice__inserted")
    assert result.updated_state.edges[2].id == result.data["new_edge_id"]


@pytest.mark.parametrize(
    "node_id",
    (
        "",
        "   ",
        "1bad",
        "é",
        "bad.name",
        "_bad",
        "continue",
        "fork",
        "on_success",
        "a" * 39,
    ),
)
def test_splice_transform_public_dispatch_rejects_runtime_invalid_node_id_atomically(node_id: str) -> None:
    state = _state()
    state_before = state.to_dict()
    context = _context()
    arguments = {
        **_arguments(),
        "node": {**_arguments()["node"], "id": node_id},
    }

    with pytest.raises(ToolArgumentError, match="splice_transform arguments"):
        execute_tool(
            "splice_transform",
            arguments,
            state,
            context.catalog,
            plugin_snapshot=context.plugin_snapshot,
        )

    assert state.to_dict() == state_before
    assert state.version == 4


@pytest.mark.parametrize("node_id", ("a", "valid_id-1", "Z9"))
def test_splice_transform_public_dispatch_accepts_runtime_valid_node_id_and_round_trips(node_id: str) -> None:
    state = _state()
    context = _context()
    arguments = {
        **_arguments(),
        "node": {**_arguments()["node"], "id": node_id},
    }

    result = execute_tool(
        "splice_transform",
        arguments,
        state,
        context.catalog,
        plugin_snapshot=context.plugin_snapshot,
    )

    assert result.success, result.data
    assert result.updated_state.nodes[1].id == node_id
    settings = load_settings_from_yaml_string(generate_public_yaml(result.updated_state), expand_env_vars=False)
    assert settings.transforms[1].name == node_id


@pytest.mark.parametrize(
    ("state_factory", "arguments"),
    [
        (lambda: _state(), {**_arguments(), "predecessor_id": "missing"}),
        (lambda: _state(), {**_arguments(), "successor_id": "missing"}),
        (
            lambda: replace(_state(), edges=tuple(edge for edge in _state().edges if edge.id != "before-after")),
            _arguments(),
        ),
        (
            lambda: replace(
                _state(),
                nodes=(
                    replace(_state().nodes[0], node_type="gate", plugin=None, condition="True", routes={"true": "middle"}),
                    _state().nodes[1],
                ),
            ),
            _arguments(),
        ),
        (
            lambda: replace(_state(), nodes=(replace(_state().nodes[0], on_error="failure"), _state().nodes[1])),
            _arguments(),
        ),
        (
            lambda: replace(_state(), nodes=(replace(_state().nodes[0], fork_to=("result",)), _state().nodes[1])),
            _arguments(),
        ),
        (
            lambda: replace(_state(), nodes=(replace(_state().nodes[0], node_type="coalesce"), _state().nodes[1])),
            _arguments(),
        ),
        (
            lambda: replace(_state(), nodes=(replace(_state().nodes[0], node_type="queue"), _state().nodes[1])),
            _arguments(),
        ),
        (
            lambda: replace(
                _state(),
                edges=(
                    *_state().edges,
                    EdgeSpec(
                        id="before-result-ambiguous",
                        from_node="before",
                        to_node="result",
                        edge_type="on_success",
                        label=None,
                    ),
                ),
            ),
            _arguments(),
        ),
        (
            lambda: replace(
                _state(),
                nodes=(*_state().nodes, _node("other", input_name="middle", output_name="other_out")),
            ),
            _arguments(),
        ),
        (
            lambda: replace(
                _state(),
                outputs=(*_state().outputs, replace(_state().outputs[0], name="middle")),
            ),
            _arguments(),
        ),
        (
            lambda: replace(_state(), edges=(*_state().edges, _state().edges[1])),
            _arguments(),
        ),
        (
            lambda: replace(_state(), nodes=(*_state().nodes, _state().nodes[1])),
            _arguments(),
        ),
        (lambda: _state(), {**_arguments(), "successor_id": "result"}),
        (
            lambda: _state(),
            {
                **_arguments(),
                "node": {**_arguments()["node"], "id": "result"},
            },
        ),
    ],
    ids=(
        "missing-predecessor",
        "missing-successor",
        "non-direct",
        "gate",
        "error-route",
        "fork",
        "coalesce",
        "queue",
        "ambiguous-visual-path",
        "multiple-consumers",
        "sink-connection",
        "duplicate-edge-id",
        "duplicate-node-id",
        "sink-successor",
        "inserted-id-collides-with-sink",
    ),
)
def test_splice_transform_rejects_unsupported_topology_atomically(
    state_factory: Callable[[], CompositionState],
    arguments: dict[str, object],
) -> None:
    state = state_factory()

    result = call_declared_tool("splice_transform", arguments, state, _context())

    assert not result.success
    assert result.updated_state is state
    assert result.updated_state.version == state.version


def test_splice_transform_rejects_derived_edge_collision_atomically() -> None:
    state = _state()
    collision = EdgeSpec(
        id="before-after__splice__inserted",
        from_node="after",
        to_node="result",
        edge_type="on_success",
        label=None,
    )
    state = replace(state, edges=(*state.edges, collision))

    result = call_declared_tool("splice_transform", _arguments(), state, _context())

    assert not result.success
    assert result.updated_state is state


def test_splice_transform_rejects_connection_name_exhaustion_atomically() -> None:
    state = _state()
    extra_outputs = tuple(
        OutputSpec(
            name="inserted_out" if index == 1 else f"inserted_out_{index}",
            plugin="json",
            options={"schema": {"mode": "observed"}},
            on_write_failure="discard",
        )
        for index in range(1, 33)
    )
    state = replace(state, outputs=(*state.outputs, *extra_outputs))

    result = call_declared_tool("splice_transform", _arguments(), state, _context())

    assert not result.success
    assert result.updated_state is state
    assert "collision-free" in result.validation.errors[0].message


def test_splice_transform_node_options_redaction_omits_values() -> None:
    sentinel = "unique-user-option-sentinel"
    arguments = _arguments(options={"nested": {"secretish": sentinel}, "schema": {"mode": "observed"}})

    redacted = redact_tool_call_arguments(
        "splice_transform",
        arguments,
        telemetry=NoopRedactionTelemetry(),
    )

    assert sentinel not in json.dumps(redacted, sort_keys=True)
    assert redacted["predecessor_id"] == "before"
    assert redacted["successor_id"] == "after"
