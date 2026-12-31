"""Offline compose-loop admission for deployment-required controls."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch
from uuid import UUID

import pytest
from pydantic import SecretBytes

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.composer_messages import ComposerMessage, ToolResultMessage
from elspeth.contracts.composer_result_origin import ToolResultOrigin, ToolResultVariant
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.plugin_capabilities import ControlMode, PluginCapability
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.plugins.transforms.aws.guardrail_profiles import BedrockGuardrailProfileSettings
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.hint_projection import project_request_messages
from elspeth.web.composer.state import CompositionState, OutputSpec, PipelineMetadata, SourceSpec
from elspeth.web.composer.tools import ToolResult
from elspeth.web.composer.tools._common import _serialize_set_pipeline_arguments
from elspeth.web.config import WebSettings
from elspeth.web.plugin_policy.availability import build_plugin_snapshot
from elspeth.web.plugin_policy.compiler import compile_web_plugin_policy
from elspeth.web.plugin_policy.coverage import control_coverage_findings
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.plugin_policy.profiles import OperatorProfileRegistry, RuntimeWebPluginConfig
from tests.helpers.session_fences import fenced_operation_context
from tests.helpers.tool_calls import execute_tool
from tests.integration.web.composer.test_freeform_proposal_prevalidation import (
    _Harness,
    _harness,
    _incremental_base_state,
    _persisted_tool_content,
    _record_phase3_outcomes,
    _ScriptedLLM,
    _tool_turn,
)
from tests.unit.web.composer.test_planner_authoring_aids import _catalog_with_llm_source, _compiler_manager_with_llm_source, _empty_state
from tests.unit.web.composer.test_required_control_autowire import _bare_llm_candidate, _with_authored_controls


class _ProfileInventory:
    def has_server_ref(self, name: str) -> bool:
        return name == "OPENROUTER_API_KEY"

    def has_user_ref(self, principal: str, name: str) -> bool:
        del principal, name
        return False

    def has_ref(self, principal: str, name: str) -> bool:
        del principal
        return self.has_server_ref(name)

    def server_generation(self, name: str) -> str | None:
        return "test-generation" if self.has_server_ref(name) else None

    def user_generation(self, principal: str, name: str) -> str | None:
        del principal, name
        return None


def _required_textract_policy(tmp_path: Path, *, remote_manifests: bool = False) -> tuple[PolicyCatalogView, PluginAvailabilitySnapshot]:
    settings = WebSettings(
        data_dir=tmp_path,
        composer_model="test/planner",
        composer_max_composition_turns=3,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=2,
        composer_timeout_seconds=20.0,
        composer_rate_limit_per_minute=10,
        shareable_link_signing_key=SecretBytes(b"0" * 32),
        deployment_aws_region="ap-southeast-2",
        aws_s3_source_profiles=({"alias": "manifests", "bucket": "example-inputs", "prefix": "incoming"},) if remote_manifests else (),
        aws_textract_profiles=({"alias": "acceptance-docs", "bucket": "operator-owned-docs", "key_prefix": "org/acme"},),
        llm_profiles={
            "sonnet": {
                "provider": "openrouter",
                "model": "anthropic/claude-sonnet-4.6",
                "credential_scope": "server",
                "credential_ref": "OPENROUTER_API_KEY",
            }
        },
        default_llm_profile="sonnet",
        plugin_allowlist=(
            *(("source:aws_s3",) if remote_manifests else ()),
            "transform:aws_textract_document_analysis",
            "transform:aws_bedrock_prompt_shield",
            "transform:aws_bedrock_content_safety",
            "transform:value_transform",
        ),
        plugin_preferences={
            PluginCapability.PROMPT_SHIELD: ("transform:aws_bedrock_prompt_shield",),
            PluginCapability.CONTENT_SAFETY: ("transform:aws_bedrock_content_safety",),
        },
        plugin_control_modes={
            PluginCapability.PROMPT_SHIELD: ControlMode.REQUIRED,
            PluginCapability.CONTENT_SAFETY: ControlMode.REQUIRED,
        },
        bedrock_guardrail_profiles=(
            BedrockGuardrailProfileSettings(
                alias="prompt-approved",
                plugin="aws_bedrock_prompt_shield",
                guardrail_identifier="operatorpromptguardrail",
                guardrail_version="1",
                region="ap-southeast-2",
            ),
            BedrockGuardrailProfileSettings(
                alias="content-approved",
                plugin="aws_bedrock_content_safety",
                guardrail_identifier="operatorcontentguardrail",
                guardrail_version="1",
                region="ap-southeast-2",
            ),
        ),
        bedrock_guardrail_default_profiles={
            "aws_bedrock_prompt_shield": "prompt-approved",
            "aws_bedrock_content_safety": "content-approved",
        },
    )
    runtime = RuntimeWebPluginConfig.from_settings(settings)
    policy = compile_web_plugin_policy(registry=_compiler_manager_with_llm_source(), settings=runtime)
    profiles = OperatorProfileRegistry(policy=policy, settings=runtime)
    catalog = _catalog_with_llm_source()
    snapshot = build_plugin_snapshot(
        policy=policy,
        catalog=catalog,
        profiles=profiles,
        principal_scope="local:freeform-required-controls",
        secret_inventory=_ProfileInventory(),
        generation_key=b"freeform-required-controls-test-key",
    )
    return PolicyCatalogView(catalog, snapshot, profiles), snapshot


def _textract_llm_mapper_args(tmp_path: Path) -> dict[str, Any]:
    return {
        "source": {
            "plugin": "csv",
            "on_success": "manifest_rows",
            "options": {
                "schema": {
                    "mode": "fixed",
                    "fields": ["doc_key: str"],
                }
            },
            "on_validation_failure": "discard",
            "inline_blob": {
                "filename": "manifest.csv",
                "mime_type": "text/csv",
                "content": "doc_key\ninbox/document.pdf\n",
                "description": "One document manifest row",
            },
        },
        "nodes": [
            {
                "id": "extract_document",
                "node_type": "transform",
                "plugin": "aws_textract_document_analysis",
                "input": "manifest_rows",
                "on_success": "extracted_rows",
                "on_error": "discard",
                "options": {
                    "profile": "acceptance-docs",
                    "schema": {
                        "mode": "flexible",
                        "fields": [
                            {"name": "doc_key", "field_type": "str", "required": True},
                        ],
                    },
                    "required_input_fields": ["doc_key"],
                    "key_field": "doc_key",
                    "feature_types": ["TABLES", "FORMS"],
                    "text_field": "document_text",
                    "page_count_field": "page_count",
                },
            },
            {
                "id": "summarise_document",
                "node_type": "transform",
                "plugin": "llm",
                "input": "extracted_rows",
                "on_success": "summarised_rows",
                "on_error": "discard",
                "options": {
                    "profile": "sonnet",
                    "system_prompt": "You summarise documents. Reply with a short summary only.",
                    "prompt_template": "Summarise this document: {{ row.document_text }}",
                    "required_input_fields": ["document_text"],
                    "response_field": "summary",
                    "schema": {"mode": "observed", "guaranteed_fields": ["summary"]},
                },
            },
            {
                "id": "shape_result",
                "node_type": "transform",
                "plugin": "field_mapper",
                "input": "summarised_rows",
                "on_success": "output_rows",
                "on_error": "discard",
                "options": {
                    "mapping": {"summary": "summary"},
                    "select_only": True,
                    "schema": {"mode": "observed", "guaranteed_fields": ["summary"]},
                },
            },
        ],
        "edges": [],
        "outputs": [
            {
                "sink_name": "output_rows",
                "plugin": "json",
                "options": {
                    "path": str(tmp_path / "outputs" / "00000000-0000-4000-8000-000000000001" / "summary.jsonl"),
                    "schema": {"mode": "observed"},
                    "format": "jsonl",
                    "mode": "write",
                    "collision_policy": "auto_increment",
                },
                "on_write_failure": "discard",
            }
        ],
        "metadata": {"name": "Textract summary", "description": "Extract, summarise, and shape one document."},
    }


def _node_plugins(candidate: dict[str, Any]) -> list[str]:
    return [str(node["plugin"]) for node in candidate["nodes"]]


async def _incremental_textract_state(
    tmp_path: Path,
    *,
    harness: Any,
    view: PolicyCatalogView,
    snapshot: PluginAvailabilitySnapshot,
) -> tuple[CompositionState, dict[str, Any]]:
    args = _textract_llm_mapper_args(tmp_path)
    with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as create_context:
        blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
            UUID(harness.session_id),
            "manifest.csv",
            b"doc_key\ninbox/document.pdf\n",
            "text/csv",
            session_operation_context=create_context,
            origin=UserRequest(),
        )
    args["source"] = {
        "plugin": "csv",
        "on_success": "manifest_rows",
        "blob_id": str(blob.id),
        "options": {
            "schema": {
                "mode": "fixed",
                "fields": ["doc_key: str"],
            },
        },
        "on_validation_failure": "discard",
    }
    output = args["outputs"][0]
    output["options"]["path"] = str(tmp_path / "outputs" / harness.session_id / "summary.jsonl")
    args["outputs"] = []
    result = execute_tool(
        "set_pipeline",
        args,
        _empty_state(),
        view,
        plugin_snapshot=snapshot,
        data_dir=str(tmp_path),
        session_engine=harness.engine,
        session_id=harness.session_id,
        user_id="proposal-prevalidation-user",
        validate_arguments=True,
        require_data_dir_for_paths=True,
        raise_schema_argument_errors=True,
    )
    assert result.success is True
    assert result.validation.is_valid is False
    return result.updated_state, output


def _apply_fixture_tool(
    harness: _Harness,
    view: PolicyCatalogView,
    snapshot: PluginAvailabilitySnapshot,
    tmp_path: Path,
    state: CompositionState,
    tool_name: str,
    arguments: dict[str, Any],
) -> CompositionState:
    result = execute_tool(
        tool_name,
        arguments,
        state,
        view,
        plugin_snapshot=snapshot,
        data_dir=str(tmp_path),
        session_engine=harness.engine,
        session_id=harness.session_id,
        user_id="proposal-prevalidation-user",
        validate_arguments=True,
        require_data_dir_for_paths=True,
    )
    assert result.success and result.validation.is_valid, result.validation.errors
    return result.updated_state


async def _fixture_graph(
    harness: _Harness, view: PolicyCatalogView, snapshot: PluginAvailabilitySnapshot, tmp_path: Path
) -> tuple[CompositionState, dict[str, Any]]:
    incomplete, output = await _incremental_textract_state(tmp_path, harness=harness, view=view, snapshot=snapshot)
    complete = _apply_fixture_tool(harness, view, snapshot, tmp_path, incomplete, "set_output", output)
    arguments, error = _serialize_set_pipeline_arguments(complete)
    assert error is None and arguments is not None
    return complete, arguments


async def _compose(
    harness: _Harness,
    view: PolicyCatalogView,
    before: CompositionState,
    tool: str,
    arguments: dict[str, Any],
    *,
    expect_refusal: bool = False,
) -> Any:
    projected_requests: list[list[ComposerMessage]] = []

    def capture_projection(messages: list[ComposerMessage], offered: frozenset[str]) -> list[ComposerMessage]:
        projected = project_request_messages(messages, offered)
        projected_requests.append(list(projected))
        return projected

    with patch("elspeth.web.composer.service.project_request_messages", side_effect=capture_projection):
        result, _llm = await _compose_seen_by_model(harness, view, before, tool, arguments)
    if expect_refusal:
        refusal_rows = [
            message
            for messages in projected_requests
            for message in messages
            if isinstance(message, ToolResultMessage) and message.tool_call_id == "call_control_admission"
        ]
        assert refusal_rows
        for row in refusal_rows:
            assert row.origin == ToolResultOrigin(tool, ToolResultVariant.COMPLETED)
    return result


async def _compose_seen_by_model(
    harness: _Harness, view: PolicyCatalogView, before: CompositionState, tool: str, arguments: dict[str, Any]
) -> tuple[Any, _ScriptedLLM]:
    llm = _ScriptedLLM(_tool_turn("call_control_admission", tool, arguments))
    with (
        patch.object(harness.service._policy_context, "build", return_value=(view.snapshot, view)),
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
    ):
        result = await harness.service.compose(
            "Apply the requested composition edit.",
            [],
            before,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )
    return result, llm


async def _assert_outcome(
    harness: _Harness,
    before: CompositionState,
    result: Any,
    mode: str,
    case: str,
    tool: str,
    arguments: dict[str, Any],
    accepted_ids: set[str],
) -> None:
    proposals = await harness.sessions.list_composition_proposals(UUID(harness.session_id))
    if case == "new-gap":
        feedback = json.loads(_persisted_tool_content(harness, "call_control_admission"))
        assert feedback["success"] is False
        assert feedback["validation"]["errors"][0]["error_code"] == "required_control_coverage"
        assert not proposals
        assert result.state is before
        assert {node.id for node in result.state.nodes} == {node.id for node in before.nodes}
    elif mode == "explicit_approve":
        (proposal,) = proposals
        assert result.state is before
        assert proposal.tool_name == tool
        if tool != "set_pipeline":
            assert deep_thaw(proposal.arguments_json) == arguments
        else:
            assert {node["id"] for node in proposal.arguments_json["nodes"]} == accepted_ids
            assert _wiring(deep_thaw(proposal.arguments_json["nodes"])) == _wiring(arguments["nodes"])
    else:
        assert not proposals
        assert result.state.version > before.version
        assert {node.id for node in result.state.nodes} == accepted_ids
        if tool == "set_pipeline":
            assert _wiring(result.state.to_dict()["nodes"]) == _wiring(arguments["nodes"])


def _wiring(nodes: list[dict[str, Any]]) -> list[tuple[str, str, str, str, str]]:
    return [(node["id"], node["plugin"], node["input"], node["on_success"], node["on_error"]) for node in nodes]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize("case", ["new-gap", "unrelated", "covered"])
async def test_set_pipeline_admits_only_edits_without_new_required_control_gaps(
    tmp_path: Path, mode: Literal["auto_commit", "explicit_approve"], case: str
) -> None:
    harness = _harness(tmp_path)
    view, snapshot = _required_textract_policy(tmp_path)
    bare, args = await _fixture_graph(harness, view, snapshot, tmp_path)
    before = bare if case == "unrelated" else _incremental_base_state(tmp_path)
    args["metadata"]["description"] = "A revised description."
    if case == "covered":
        args = _with_authored_controls(args, llm_id="summarise_document")
    authored = deepcopy(args)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode=mode, density_default="high", actor="user:proposal-prevalidation-user"
    )
    result = await _compose(harness, view, before, "set_pipeline", args, expect_refusal=case == "new-gap")
    assert args == authored
    await _assert_outcome(harness, before, result, mode, case, "set_pipeline", args, {node["id"] for node in args["nodes"]})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize("case", ["new-gap", "unrelated", "covered"])
async def test_incremental_admission_preserves_the_planner_call_and_node_ids(
    tmp_path: Path, mode: Literal["auto_commit", "explicit_approve"], case: str
) -> None:
    harness = _harness(tmp_path)
    view, snapshot = _required_textract_policy(tmp_path)
    bare, args = await _fixture_graph(harness, view, snapshot, tmp_path)
    if case == "unrelated":
        before = bare
        tool = "set_metadata"
        arguments = {"patch": {"name": "Revised pipeline title"}}
    else:
        covered = _with_authored_controls(args, llm_id="summarise_document")
        if case == "covered":
            llm_node = next(node for node in covered["nodes"] if node["id"] == "summarise_document")
            llm_node["on_error"] = "output_rows"
        before = _apply_fixture_tool(harness, view, snapshot, tmp_path, bare, "set_pipeline", covered)
        tool = "upsert_node"
        arguments = {
            "routing_only": True,
            "id": "summarise_document",
            "node_type": "transform",
            "input": "shielded_rows",
            "on_error": "output_rows" if case == "new-gap" else "discard",
        }
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode=mode, density_default="high", actor="user:proposal-prevalidation-user"
    )
    result = await _compose(harness, view, before, tool, arguments, expect_refusal=case == "new-gap")
    await _assert_outcome(harness, before, result, mode, case, tool, arguments, {node.id for node in before.nodes})


def _tighten_summary_node() -> dict[str, Any]:
    """A second LLM step that reads the first step's summary, authored without either control."""
    return {
        "id": "tighten_summary",
        "plugin": "llm",
        "options": {
            "profile": "sonnet",
            "system_prompt": "You tighten summaries. Reply with the tightened summary only.",
            "prompt_template": "Tighten this summary: {{ row.summary }}",
            "required_input_fields": ["summary"],
            "response_field": "tight_summary",
            "schema": {"mode": "observed", "guaranteed_fields": ["tight_summary"]},
        },
        "on_error": "discard",
    }


def _with_added_llm_step(pipeline: dict[str, Any]) -> dict[str, Any]:
    """Whole-graph arguments with ``tighten_summary`` inserted between the first LLM step and the mapper."""
    drafted = deepcopy(pipeline)
    mapper = next(node for node in drafted["nodes"] if node["id"] == "shape_result")
    added = {**_tighten_summary_node(), "node_type": "transform", "input": mapper["input"], "on_success": "tightened_rows"}
    mapper["input"] = "tightened_rows"
    drafted["nodes"].insert(drafted["nodes"].index(mapper), added)
    return drafted


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
async def test_adding_an_llm_step_without_its_controls_is_refused_at_propose(
    tmp_path: Path, mode: Literal["auto_commit", "explicit_approve"]
) -> None:
    # The most common way to open a gap: the graph's one LLM step is fully
    # covered, and the edit inserts a second LLM step with no control of its
    # own. Under REQUIRED the call is refused, names the control, publishes no
    # proposal and leaves the graph as it was.
    harness = _harness(tmp_path)
    view, snapshot = _required_textract_policy(tmp_path)
    bare, args = await _fixture_graph(harness, view, snapshot, tmp_path)
    before = _apply_fixture_tool(
        harness, view, snapshot, tmp_path, bare, "set_pipeline", _with_authored_controls(args, llm_id="summarise_document")
    )
    arguments = {"predecessor_id": "screen_response", "successor_id": "shape_result", "node": _tighten_summary_node()}
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode=mode, density_default="high", actor="user:proposal-prevalidation-user"
    )
    result = await _compose(harness, view, before, "splice_transform", arguments, expect_refusal=True)
    await _assert_outcome(harness, before, result, mode, "new-gap", "splice_transform", arguments, {node.id for node in before.nodes})


@pytest.mark.asyncio
async def test_set_pipeline_refuses_an_uncovered_copy_before_start(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    view, snapshot = _required_textract_policy(tmp_path)
    _, args = await _fixture_graph(harness, view, snapshot, tmp_path)
    drafted = _with_authored_controls(args, llm_id="summarise_document")
    llm = next(node for node in drafted["nodes"] if node["id"] == "summarise_document")
    control = next(node for node in drafted["nodes"] if node["id"] == "screen_response")
    llm["on_success"] = "rewrite_in"
    rewrite = {
        "id": "shorten_summary",
        "node_type": "transform",
        "plugin": "value_transform",
        "input": "rewrite_in",
        "on_success": control["input"],
        "on_error": "discard",
        "options": {
            "schema": {"mode": "observed"},
            "operations": [
                {"target": "full_summary", "expression": "row['summary']"},
                {"target": "summary", "expression": "'long' if 'REST' in row['summary'] else 'short'"},
            ],
        },
    }
    drafted["nodes"].insert(drafted["nodes"].index(control), rewrite)
    before = _incremental_base_state(tmp_path)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode="auto_commit", density_default="high", actor="user:proposal-prevalidation-user"
    )

    result, llm = await _compose_seen_by_model(harness, view, before, "set_pipeline", drafted)

    # The check reads the text as the model wrote it; the copy moves behind it.
    (tool_message,) = [m for m in llm.message_snapshots[1] if m["role"] == "tool" and m["tool_call_id"] == "call_control_admission"]
    message = json.loads(tool_message["content"])["validation"]["errors"][0]["message"]
    assert "fields [summary]" in message
    assert "move 'shorten_summary' behind it" in message
    assert "full_summary" not in message
    assert "Add each control" not in message

    await _assert_outcome(
        harness,
        before,
        result,
        "auto_commit",
        "new-gap",
        "set_pipeline",
        drafted,
        {node["id"] for node in drafted["nodes"]},
    )


@pytest.mark.asyncio
async def test_auto_commit_refuses_new_required_control_gap_even_on_an_incomplete_candidate(tmp_path: Path) -> None:
    harness = _harness(tmp_path)
    view, snapshot = _required_textract_policy(tmp_path)
    _, args = await _fixture_graph(harness, view, snapshot, tmp_path)
    args["outputs"] = []
    before = _incremental_base_state(tmp_path)
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode="auto_commit", density_default="high", actor="user:proposal-prevalidation-user"
    )
    result = await _compose(harness, view, before, "set_pipeline", args, expect_refusal=True)
    await _assert_outcome(harness, before, result, "auto_commit", "new-gap", "set_pipeline", args, set())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "named"),
    [
        ("whole-graph", ("prompt_shield", "content_safety")),
        ("routing-edit", ("content_safety",)),
        ("added-llm-step", ("prompt_shield", "content_safety")),
    ],
)
async def test_refusal_names_each_missing_control_to_the_model_and_the_record(
    tmp_path: Path, scenario: str, named: tuple[str, ...]
) -> None:
    # Imported here: the typed refusal exists only from this change, and this
    # file's other tests also run against the release before it.
    from elspeth.web.composer.redaction import _REDACTED_RESPONSE_TEXT
    from tests.unit.web.composer.test_required_control_autowire import (
        CONTENT_SAFETY_ENTRY,
        PROMPT_SHIELD_ENTRY,
        assert_bounded_refusal_naming,
        authoring_aids_sent,
    )

    harness = _harness(tmp_path)
    view, snapshot = _required_textract_policy(tmp_path)
    bare, args = await _fixture_graph(harness, view, snapshot, tmp_path)
    covered = _with_authored_controls(args, llm_id="summarise_document")
    if scenario == "whole-graph":
        before, tool, arguments = _incremental_base_state(tmp_path), "set_pipeline", args
    elif scenario == "routing-edit":
        before = _apply_fixture_tool(harness, view, snapshot, tmp_path, bare, "set_pipeline", covered)
        tool = "upsert_node"
        arguments = {
            "routing_only": True,
            "id": "summarise_document",
            "node_type": "transform",
            "input": "shielded_rows",
            "on_error": "output_rows",
        }
    else:
        before = _apply_fixture_tool(harness, view, snapshot, tmp_path, bare, "set_pipeline", covered)
        tool = "splice_transform"
        arguments = {"predecessor_id": "screen_response", "successor_id": "shape_result", "node": _tighten_summary_node()}
    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode="auto_commit", density_default="high", actor="user:proposal-prevalidation-user"
    )
    result, llm = await _compose_seen_by_model(harness, view, before, tool, arguments)
    assert result.state is before
    # Capability order: the producer's contract.
    expected = [entry for entry in (CONTENT_SAFETY_ENTRY, PROMPT_SHIELD_ENTRY) if entry["control_capability"] in named]

    # What the model received: the typed entries, a bounded message, and every aid the message names.
    (tool_message,) = [m for m in llm.message_snapshots[1] if m["role"] == "tool" and m["tool_call_id"] == "call_control_admission"]
    (received,) = json.loads(tool_message["content"])["validation"]["errors"]
    assert received["error_code"] == "required_control_coverage"
    assert received["missing_controls"] == expected
    assert_bounded_refusal_naming(received["message"], named)
    aids = authoring_aids_sent(llm.message_snapshots[1])
    assert set(named) <= set(aids)
    assert "no_such_aid" not in aids

    # What the record keeps: the closed values survive by declaration; the plugin name is summarized.
    (persisted,) = json.loads(_persisted_tool_content(harness, "call_control_admission"))["validation"]["errors"]
    assert persisted["missing_controls"] == [{**entry, "control_plugin": _REDACTED_RESPONSE_TEXT} for entry in expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_first", ["prompt_shield", "content_safety"])
async def test_incremental_required_control_must_precede_llm(tmp_path: Path, missing_first: str) -> None:
    harness = _harness(tmp_path)
    view, snapshot = _required_textract_policy(tmp_path)
    assert dict(snapshot.control_modes) == {
        PluginCapability.PROMPT_SHIELD: ControlMode.REQUIRED,
        PluginCapability.CONTENT_SAFETY: ControlMode.REQUIRED,
    }
    bare = _bare_llm_candidate(schema={"mode": "observed", "guaranteed_fields": ["assessment"]})
    source = bare["source"]
    inline = source["inline_blob"]
    with fenced_operation_context(harness.engine, harness.session_id, operation_kind=SessionOperationKind.CREATE) as operation:
        blob = await BlobServiceImpl(harness.engine, tmp_path).create_blob(
            UUID(harness.session_id),
            inline["filename"],
            inline["content"].encode(),
            inline["mime_type"],
            session_operation_context=operation,
            origin=UserRequest(),
        )
    sink = bare["outputs"][0]
    before = CompositionState(
        source=SourceSpec(
            plugin=source["plugin"],
            on_success=source["on_success"],
            options={**source["options"], "path": blob.storage_path, "blob_ref": str(blob.id)},
            on_validation_failure=source["on_validation_failure"],
        ),
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(
                name=sink["sink_name"],
                plugin=sink["plugin"],
                options={**sink["options"], "path": str(tmp_path / "outputs" / harness.session_id / "assessments.json")},
                on_write_failure=sink["on_write_failure"],
            ),
        ),
        metadata=PipelineMetadata(name="Assess support tickets"),
        version=1,
    )
    shield, llm_node, safety = _with_authored_controls(bare, llm_id="assess_ticket")["nodes"]
    complement, missing = (safety, shield) if missing_first == "prompt_shield" else (shield, safety)
    assert shield["input"] == source["on_success"]
    assert llm_node["input"] == shield["on_success"]
    assert safety["input"] == llm_node["on_success"]

    await harness.sessions.update_composer_preferences(
        UUID(harness.session_id), trust_mode="auto_commit", density_default="high", actor="user:proposal-prevalidation-user"
    )
    # Keep the other REQUIRED capability satisfied so the refused LLM call
    # isolates this one. The exact same LLM arguments work after adding it.
    llm = _ScriptedLLM(
        _tool_turn("call_complement", "upsert_node", complement),
        _tool_turn("call_llm_too_early", "upsert_node", llm_node),
        _tool_turn("call_missing_control", "upsert_node", missing),
        _tool_turn("call_covered_llm", "upsert_node", llm_node),
    )
    with (
        patch.object(harness.service._policy_context, "build", return_value=(snapshot, view)),
        patch.object(harness.service._provider_gateway, "_call_llm", new=llm),
        _record_phase3_outcomes(harness.service) as batches,
    ):
        result = await harness.service.compose(
            "Build the controlled ticket assessment pipeline.",
            [],
            before,
            session_id=harness.session_id,
            user_id="proposal-prevalidation-user",
            user_message_id=harness.user_message_id,
        )

    complement_result, refusal, missing_result, covered = [outcome for batch in batches for outcome in batch]
    for outcome in (complement_result, missing_result, covered):
        assert isinstance(outcome.response, ToolResult)
        assert outcome.response.success is True
        assert outcome.post_version > outcome.pre_version

    assert isinstance(refusal.response, ToolResult)
    assert refusal.response.success is False
    assert refusal.pre_version == refusal.post_version == complement_result.post_version
    assert refusal.response.updated_state is complement_result.response.updated_state
    (reason,) = refusal.response.validation.errors
    assert reason.error_code == "required_control_coverage"
    # Only the control still missing is named; the complement is already in place.
    assert [control.plugin for control in reason.missing_controls] == [missing["plugin"]]

    # Content safety is admitted even while the LLM stream has no producer.
    safety_result = complement_result if missing_first == "prompt_shield" else missing_result
    assert any(error.error_code == "node_input_not_reachable" for error in safety_result.response.validation.errors)
    assert set(_wiring(result.state.to_dict()["nodes"])) == set(_wiring([shield, llm_node, safety]))
    assert not control_coverage_findings(result.state, PluginCapability.PROMPT_SHIELD)
    assert not control_coverage_findings(result.state, PluginCapability.CONTENT_SAFETY)
