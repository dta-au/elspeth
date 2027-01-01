"""Composer tool coverage for widened blob_ref inline-content authoring."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from elspeth.contracts.blobs_inline import is_widened_blob_ref
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.plugin_assistance import ComposerHint
from elspeth.contracts.plugin_capabilities import PluginCapability
from elspeth.plugins.transforms.llm import generated_text_output_fields, query_input_fields
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.protocol import CatalogService, PluginKind
from elspeth.web.catalog.schemas import PluginSchemaInfo, PluginSummary
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.composer.tools import ToolResult, get_tool_definitions
from elspeth.web.composer.tools import blobs as blob_tools
from elspeth.web.composer.tools._common import _SERVER_OWNED_SOURCE_OPTION_KEYS
from elspeth.web.composer.yaml_generator import generate_pipeline_dict
from elspeth.web.coordination.sqlite_authority import SQLiteLocalSessionOperationAuthority
from elspeth.web.interpretation_state import (
    INTERPRETATION_REQUIREMENTS_KEY,
    InterpretationReviewPending,
    materialize_state_for_execution,
    pending_execution_interpretation_sites,
)
from elspeth.web.plugin_policy.coverage import control_coverage_findings
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from elspeth.web.provider_config_policy import AWS_S3_ENDPOINT_URL_POLICY_ERROR
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import blobs_table, chat_messages_table, sessions_table
from elspeth.web.sessions.schema import initialize_session_schema
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.composer_effect_origins import effect_binder
from tests.helpers.session_fences import fenced_operation_context
from tests.helpers.tool_calls import execute_tool as _execute_tool


def _empty_state() -> CompositionState:
    return CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


def _inline_ref_state() -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={"path": "/tmp/input.csv", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="classify",
                node_type="transform",
                plugin="llm",
                input="rows",
                on_success="classified",
                on_error="discard",
                options={
                    "provider": "openrouter",
                    "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    "model": "openai/gpt-4o",
                    "system_prompt": "You classify each input row. Reply with one category label.",
                    "prompt_template": "Placeholder",
                    "required_input_fields": [],
                    "schema": {"mode": "observed"},
                },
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
                name="classified",
                plugin="json",
                options={"path": "/tmp/output.jsonl", "format": "jsonl", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _field_declaring_sink_state(tmp_path: Path) -> CompositionState:
    """csv(text) -> llm(label) -> json sink that declares both fields."""
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options={
                "path": str(tmp_path / "input.csv"),
                "schema": {"mode": "flexible", "fields": ["text: str"], "guaranteed_fields": ["text"]},
            },
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="classify",
                node_type="transform",
                plugin="llm",
                input="rows",
                on_success="classified",
                on_error="discard",
                options={
                    "provider": "openrouter",
                    "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    "model": "openai/gpt-4o",
                    "system_prompt": "You classify each input row. Reply with one category label.",
                    "prompt_template": "Classify {{ row.text }}",
                    "required_input_fields": ["text"],
                    "response_field": "label",
                    "schema": {"mode": "observed"},
                },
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
                name="classified",
                plugin="json",
                options={
                    "path": str(tmp_path / "output.jsonl"),
                    "format": "jsonl",
                    "schema": {"mode": "flexible", "fields": ["text: str", "label: str"]},
                },
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _named_sources_state() -> CompositionState:
    return CompositionState(
        sources={
            "orders": SourceSpec(
                plugin="csv",
                on_success="orders_rows",
                options={"path": "/tmp/orders.csv", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
            "refunds": SourceSpec(
                plugin="json",
                on_success="refund_rows",
                options={"path": "/tmp/refunds.jsonl", "schema": {"mode": "observed"}},
                on_validation_failure="discard",
            ),
        },
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _aws_s3_endpoint_state() -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="aws_s3",
            on_success="main",
            options={},
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(
                name="main",
                plugin="aws_s3",
                options={},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=5,
    )


class _Catalog:
    def list_sources(self) -> list[PluginSummary]:
        return [
            PluginSummary(name="csv", description="CSV source", plugin_type="source", config_fields=[]),
            PluginSummary(name="json", description="JSON source", plugin_type="source", config_fields=[]),
            PluginSummary(name="text", description="Text source", plugin_type="source", config_fields=[]),
        ]

    def list_sinks(self) -> list[PluginSummary]:
        return [PluginSummary(name="json", description="JSON sink", plugin_type="sink", config_fields=[])]

    def list_transforms(self) -> list[PluginSummary]:
        return [PluginSummary(name="llm", description="LLM transform", plugin_type="transform", config_fields=[])]

    def get_schema(self, plugin_type: PluginKind, plugin_name: str) -> PluginSchemaInfo:
        return PluginSchemaInfo(
            name=plugin_name,
            plugin_type=plugin_type,
            description=f"{plugin_name} {plugin_type}",
            json_schema={"title": plugin_name, "properties": {"path": {"type": "string"}}},
            knob_schema={"fields": []},
        )

    def post_call_hints(
        self,
        *,
        plugin_type: PluginKind,
        plugin_name: str,
        tool_name: str,
        config_snapshot: Mapping[str, object],
    ) -> tuple[ComposerHint, ...]:
        return ()


def _catalog() -> CatalogService:
    return cast(CatalogService, _Catalog())


def execute_tool(
    tool_name: str,
    arguments: dict[str, Any],
    state: CompositionState,
    catalog: CatalogService,
    **kwargs: Any,
) -> ToolResult:
    """Invoke the strict dispatcher with an explicit trained-operator snapshot."""
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    if "effect_origin" not in kwargs:
        kwargs["effect_origin"] = effect_binder(
            kwargs.get("session_engine"), kwargs.get("session_operation_context"), tool_name, kwargs.get("user_message_id")
        )
    return _execute_tool(
        tool_name,
        arguments,
        state,
        PolicyCatalogView.for_trained_operator(catalog, snapshot),
        plugin_snapshot=snapshot,
        **kwargs,
    )


@pytest.fixture()
def blob_env(tmp_path: Path) -> Iterator[dict[str, Any]]:
    engine = create_session_engine("sqlite:///:memory:")
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="test-user")
    session_id = str(uuid4())
    now = datetime.now(UTC)
    with engine.begin() as conn:
        conn.execute(
            sessions_table.insert().values(
                id=session_id,
                user_id="test-user",
                auth_provider_type="local",
                title="Inline Blob Test",
                created_at=now,
                updated_at=now,
            )
        )
        conn.execute(
            chat_messages_table.insert().values(
                id="user-message-1",
                session_id=session_id,
                role="user",
                content="Use this exact content.",
                raw_content=None,
                tool_calls=None,
                tool_call_id=None,
                sequence_no=1,
                writer_principal="route_user_message",
                created_at=now,
                composition_state_id=None,
                parent_assistant_id=None,
            )
        )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "blobs").mkdir()
    with fenced_operation_context(engine, session_id) as context:
        yield {
            "engine": engine,
            "session_id": session_id,
            "data_dir": str(data_dir),
            "operation": context,
            "authority": SQLiteLocalSessionOperationAuthority(engine),
        }


def _create_blob(
    blob_env: dict[str, Any],
    *,
    filename: str = "prompt.txt",
    mime_type: str = "text/plain",
    content: str = "System prompt",
    llm_authored: bool = False,
) -> ToolResult:
    provenance_kwargs = (
        {
            "composer_model_identifier": "test-model",
            "composer_model_version": "test-model-v1",
            "composer_provider": "test-provider",
            "composer_skill_hash": "a" * 64,
            "tool_arguments_hash": "b" * 64,
        }
        if llm_authored
        else {}
    )
    return execute_tool(
        "create_blob",
        {"filename": filename, "mime_type": mime_type, "content": content},
        _empty_state(),
        _catalog(),
        data_dir=blob_env["data_dir"],
        session_engine=blob_env["engine"],
        session_id=blob_env["session_id"],
        session_operation_context=blob_env["operation"],
        session_operation_authority=blob_env["authority"],
        user_message_id="user-message-1",
        user_message_content="Generate a source for me." if llm_authored else f"Use this exact content:\n{content}",
        **provenance_kwargs,
    )


def _mark_blob_pending(blob_env: dict[str, Any], blob_id: str) -> None:
    with blob_env["engine"].begin() as conn:
        conn.execute(blobs_table.update().where(blobs_table.c.id == blob_id).values(status="pending"))


class TestListComposerBlobs:
    def test_returns_h4_visibility_shape_without_free_text_or_content(self, blob_env: dict[str, Any]) -> None:
        create = _create_blob(blob_env, filename="prompt.txt", content="Do not leak this prompt.")
        assert create.success is True

        result = execute_tool(
            "list_composer_blobs",
            {},
            _empty_state(),
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is True
        assert list(result.data) == ["blobs"]
        descriptor = result.data["blobs"][0]
        assert set(descriptor) == {"blob_id", "created_at", "mime_type", "size_bytes", "content_hash", "filename"}
        assert datetime.fromisoformat(descriptor["created_at"]).tzinfo == UTC
        assert descriptor["blob_id"] == create.data["blob_id"]
        assert descriptor["content_hash"] == create.data["content_hash"]
        assert "source_description" not in descriptor
        assert "content" not in descriptor
        assert "preview" not in descriptor

    def test_only_ready_blobs_are_returned(self, blob_env: dict[str, Any]) -> None:
        ready = _create_blob(blob_env, filename="ready.txt", content="ready")
        pending = _create_blob(blob_env, filename="pending.txt", content="pending")
        _mark_blob_pending(blob_env, pending.data["blob_id"])

        result = execute_tool(
            "list_composer_blobs",
            {},
            _empty_state(),
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is True
        assert [blob["blob_id"] for blob in result.data["blobs"]] == [ready.data["blob_id"]]


def _resolved_rating_slot() -> dict[str, Any]:
    """A canonical resolved vague-term requirement, as an accepted interpretation card leaves it."""
    return {
        "id": "req-rating",
        "kind": "vague_term",
        "user_term": "rating",
        "draft": "1 to 5",
        "status": "resolved",
        "event_id": "evt-req-rating",
        "accepted_value": "1 to 5",
        "accepted_artifact_hash": None,
        "resolved_prompt_template_hash": stable_hash("1 to 5"),
    }


_STRUCTURED_RATING_PARTS = (
    {"kind": "text", "text": "Give a "},
    {"kind": "interpretation_ref", "requirement_id": "req-rating"},
)


def _structured_rating_node(node: NodeSpec) -> NodeSpec:
    """A coherent accepted structured prompt: the stored text is what the parts compile to."""
    return replace(
        node,
        options={
            **node.options,
            "prompt_template": "Give a 1 to 5",
            "prompt_template_parts": [dict(part) for part in _STRUCTURED_RATING_PARTS],
            "interpretation_requirements": [_resolved_rating_slot()],
        },
    )


def _forced_refusal(*_args: object, **_kwargs: object) -> str:
    return "forced refusal"


def _forced_value_error(*_args: object, **_kwargs: object) -> None:
    raise ValueError("forced refusal")


class TestWireBlobInlineRef:
    def test_assistant_created_text_prompt_wiring_opens_review(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="Assistant-authored prompt", llm_authored=True)
        assert blob.success, blob.to_dict()
        with blob_env["engine"].connect() as conn:
            row = conn.execute(blobs_table.select().where(blobs_table.c.id == blob.data["blob_id"])).one()
        assert row.creation_modality == "llm_generated"

        result = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": "node:classify.options.prompt_template", "blob_id": blob.data["blob_id"]},
            _inline_ref_state(),
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success, result.to_dict()
        assert result.updated_state.nodes[0].options["prompt_template"]["blob_ref"] == blob.data["blob_id"]
        requirements = result.updated_state.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY]
        assert any(item["kind"] == "llm_prompt_template" and item["status"] == "pending" for item in requirements)

    @pytest.mark.parametrize("field", ["prompt_template", "system_prompt"])
    def test_wiring_a_prompt_file_leaves_a_field_declaring_pipeline_valid(
        self, blob_env: dict[str, Any], tmp_path: Path, field: str
    ) -> None:
        """Binding a file must not zero the llm node's guarantees for the sink downstream."""
        state = _field_declaring_sink_state(tmp_path)
        before = state.validate()
        assert before.is_valid, [entry.to_dict() for entry in before.errors]
        blob = _create_blob(blob_env, content="Classify this row: {{ row.text }}")
        assert blob.success, blob.to_dict()

        result = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": f"node:classify.options.{field}", "blob_id": blob.data["blob_id"]},
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success, result.to_dict()
        marker = result.updated_state.nodes[0].options[field]
        assert marker["blob_ref"] == blob.data["blob_id"]
        assert marker["mode"] == "inline_content"
        assert result.validation.is_valid, [entry.to_dict() for entry in result.validation.errors]
        assert [entry.error_code for entry in result.validation.errors] == []
        assert "contract_probe_deferred" not in [entry.error_code for entry in result.validation.warnings]
        assert result.updated_state.outputs[0].options["schema"] == state.outputs[0].options["schema"]
        # The probe's stand-in text never reaches the model-facing result.
        assert "validation-probe" not in json.dumps(result.to_dict(), default=str)

    def test_set_pipeline_then_wire_query_file_keeps_query_metadata(self, blob_env: dict[str, Any], tmp_path: Path) -> None:
        state = _field_declaring_sink_state(tmp_path)
        node = state.nodes[0]
        options = dict(node.options)
        options.pop("prompt_template")
        options.pop("response_field")
        options["queries"] = [
            {
                "name": "rate",
                "input_fields": {"text": "text"},
                "template": "Rate {{ row.text }}.",
            }
        ]
        output = state.outputs[0]
        output_options = {**output.options, "schema": {"mode": "flexible", "fields": ["text: str", "rate_llm_response: str"]}}
        state = replace(state, nodes=(replace(node, options=options),), outputs=(replace(output, options=output_options),))
        stored = state.to_dict()
        source = stored["sources"]["source"]
        source["options"]["path"] = "inputs/input.csv"
        outputs = [
            {
                "sink_name": output["name"],
                "plugin": output["plugin"],
                "options": {**output["options"], "path": "outputs/output.jsonl"},
                "on_write_failure": output["on_write_failure"],
            }
            for output in stored["outputs"]
        ]
        set_result = execute_tool(
            "set_pipeline",
            {"source": source, "nodes": stored["nodes"], "edges": stored["edges"], "outputs": outputs},
            _empty_state(),
            _catalog(),
        )
        assert set_result.success, set_result.to_dict()
        blob = _create_blob(blob_env, content="Rate {{ row.text }}.")

        wired = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": "node:classify.options.queries.0.template", "blob_id": blob.data["blob_id"]},
            set_result.updated_state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert wired.success, wired.to_dict()
        wired_options = wired.updated_state.nodes[0].options
        assert query_input_fields(wired_options).external == frozenset({"text"})
        assert generated_text_output_fields(wired_options) == frozenset({"rate_llm_response"})
        for capability in (PluginCapability.PROMPT_SHIELD, PluginCapability.CONTENT_SAFETY):
            assert all(
                finding.reason != "inter_query_control_required" for finding in control_coverage_findings(wired.updated_state, capability)
            )

    @pytest.mark.parametrize("field", ["prompt_template", "system_prompt", "queries.0.template", "queries.q.template"])
    def test_binary_mime_refuses_before_writing_marker(self, blob_env: dict[str, Any], field: str) -> None:
        blob = _create_blob(blob_env, content="PDF shaped bytes")
        with blob_env["engine"].begin() as conn:
            conn.execute(blobs_table.update().where(blobs_table.c.id == blob.data["blob_id"]).values(mime_type="application/pdf"))
        state = _inline_ref_state()
        node = state.nodes[0]
        options = dict(node.options)
        options["queries"] = (
            [{"name": "q", "input_fields": {"text": "text"}, "template": "Before"}]
            if field == "queries.0.template"
            else {"q": {"input_fields": {"text": "text"}, "template": "Before"}}
        )
        state = replace(state, nodes=(replace(node, options=options),))

        result = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": f"node:classify.options.{field}", "blob_id": blob.data["blob_id"]},
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert result.validation.errors[0].error_code == "inline_blob_not_text"
        assert ".txt or .md" in result.validation.errors[0].message
        assert "PDF shaped bytes" not in result.validation.errors[0].message

    def test_wiring_a_file_replaces_a_structured_prompt(self, blob_env: dict[str, Any]) -> None:
        """Replace means replace: the prior prompt's form never blocks a file binding."""
        blob = _create_blob(blob_env, content="Replacement prompt")
        state = _inline_ref_state()
        node = _structured_rating_node(state.nodes[0])
        # A second structured node downstream: the replacement must not touch it.
        other = replace(node, id="other", input="classified", on_success="rated")
        state = replace(state, nodes=(node, other))

        result = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": "node:classify.options.prompt_template", "blob_id": blob.data["blob_id"]},
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is True, result.validation.errors
        options = result.updated_state.nodes[0].options
        assert options["prompt_template"]["blob_ref"] == blob.data["blob_id"]
        assert "prompt_template_parts" not in options
        requirements = options["interpretation_requirements"]
        # The slot the old prompt cited is gone; the file's own review is pending.
        assert [row["id"] for row in requirements if row["id"] == "req-rating"] == []
        assert [(row["kind"], row["status"]) for row in requirements] == [
            ("llm_prompt_template", "pending"),
            ("pipeline_decision", "pending"),
        ]
        assert requirements[1]["user_term"] == "prompt_injection_shield_recommendation"
        sites = pending_execution_interpretation_sites(result.updated_state)
        kinds = [(site.kind.value, site.component_id) for site in sites]
        assert ("llm_prompt_template", "classify") in kinds
        assert not [kind for kind, _component in kinds if kind == "vague_term"]
        # The original state is untouched.
        assert "prompt_template_parts" in state.nodes[0].options
        # Only the named node is replaced: the other structured prompt keeps its parts and its review.
        kept = result.updated_state.nodes[1].options
        assert [dict(part) for part in kept["prompt_template_parts"]] == [dict(part) for part in _STRUCTURED_RATING_PARTS]
        assert kept["prompt_template"] == "Give a 1 to 5"
        assert [(row["id"], row["status"]) for row in kept["interpretation_requirements"] if row["kind"] == "vague_term"] == [
            ("req-rating", "resolved")
        ]
        assert list(result.data["superseded_review_ids"]) == ["req-rating"]

    @pytest.mark.parametrize(
        ("seam", "forced", "error_code"),
        (
            ("_llm_authored_prompt_surface_error", _forced_refusal, "llm_authored_inline_blob_content"),
            ("_file_inject_blob_binding_error", _forced_refusal, "file_inject_content_not_uploaded"),
            ("_apply_inline_blob_marker", _forced_value_error, "inline_blob_field_path_invalid"),
            ("_file_inject_wired_marker_error", _forced_refusal, "file_inject_content_not_uploaded"),
            ("_inline_blob_endpoint_policy_error", _forced_refusal, "aws_s3_endpoint_url_not_allowed"),
            ("reconcile_authoritative_reviews", _forced_value_error, "review_reconciliation_failed"),
        ),
    )
    def test_a_refusal_after_the_replacement_returns_the_original_state(
        self,
        blob_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        seam: str,
        forced: Any,
        error_code: str,
    ) -> None:
        """The stripped copy is only ever the base of a success; no refusal may hand it back."""
        blob = _create_blob(blob_env, content="Replacement prompt")
        state = _inline_ref_state()
        state = replace(state, nodes=(_structured_rating_node(state.nodes[0]),))
        monkeypatch.setattr(blob_tools, seam, forced)

        result = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": "node:classify.options.prompt_template", "blob_id": blob.data["blob_id"]},
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.validation.errors[0].error_code == error_code
        assert result.updated_state is state
        assert "prompt_template_parts" in result.updated_state.nodes[0].options

    @pytest.mark.parametrize("refused_call", (2, 3))
    def test_a_canonical_refusal_after_the_replacement_returns_the_original_state(
        self,
        blob_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        refused_call: int,
    ) -> None:
        """The requirement check runs on the stored, the wired and the reconciled state; the last two follow the replacement."""
        blob = _create_blob(blob_env, content="Replacement prompt")
        state = _inline_ref_state()
        state = replace(state, nodes=(_structured_rating_node(state.nodes[0]),))
        real_check = blob_tools._composition_canonical_interpretation_requirement_error
        calls: list[int] = []

        def check(candidate: CompositionState, *, tool_name: str) -> str | None:
            calls.append(1)
            if len(calls) == refused_call:
                return "forced refusal"
            return real_check(candidate, tool_name=tool_name)

        monkeypatch.setattr(blob_tools, "_composition_canonical_interpretation_requirement_error", check)

        result = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": "node:classify.options.prompt_template", "blob_id": blob.data["blob_id"]},
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert len(calls) == refused_call
        assert result.success is False
        assert result.validation.errors[0].error_code == "interpretation_requirements_invalid"
        assert result.updated_state is state
        assert "prompt_template_parts" in result.updated_state.nodes[0].options

    def test_a_drifted_model_review_reopens_on_prompt_replacement(self, blob_env: dict[str, Any]) -> None:
        """A new prompt can be wired while the current model still needs approval."""
        blob = _create_blob(blob_env, content="Replacement prompt")
        assert isinstance(blob.data, Mapping)
        state = _inline_ref_state()
        node = _structured_rating_node(state.nodes[0])
        drifted_model_review = {
            "id": "llm_model_choice:classify",
            "kind": "llm_model_choice",
            "user_term": "llm_model_choice:classify",
            "draft": "x",
            "status": "resolved",
            "event_id": "evt-model",
            "accepted_value": "some-other-model",
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": stable_hash("some-other-model"),
        }
        requirements = [*node.options["interpretation_requirements"], drifted_model_review]
        state = replace(state, nodes=(replace(node, options={**node.options, "interpretation_requirements": requirements}),))

        result = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": "node:classify.options.prompt_template", "blob_id": blob.data["blob_id"]},
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is True, result.validation.errors
        options = result.updated_state.nodes[0].options
        assert options["prompt_template"]["blob_ref"] == blob.data["blob_id"]
        (model_review,) = [row for row in options[INTERPRETATION_REQUIREMENTS_KEY] if row["kind"] == "llm_model_choice"]
        assert model_review == {
            **drifted_model_review,
            "draft": options["model"],
            "status": "pending",
            "event_id": None,
            "accepted_value": None,
            "resolved_prompt_template_hash": None,
        }
        assert options["model"] == "openai/gpt-4o"
        blocked = materialize_state_for_execution(result.updated_state)
        assert isinstance(blocked, InterpretationReviewPending)
        assert ("classify", "llm_model_choice", "llm_model_choice:classify") in {
            (site.component_id, site.kind.value, site.user_term) for site in blocked.sites
        }

    def test_replacing_a_prompt_retires_every_vague_term_review_of_the_old_text(self, blob_env: dict[str, Any]) -> None:
        """A pending term no part cites would otherwise block the run with no card to clear it."""
        blob = _create_blob(blob_env, content="Replacement prompt")
        state = _inline_ref_state()
        node = state.nodes[0]
        cited = _resolved_rating_slot()
        uncited = {
            "id": "req-tone",
            "kind": "vague_term",
            "user_term": "friendly",
            "draft": "warm",
            "status": "pending",
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        }
        state = replace(
            state,
            nodes=(
                replace(
                    node,
                    options={
                        **node.options,
                        "prompt_template_parts": [
                            {"kind": "text", "text": "Give a "},
                            {"kind": "interpretation_ref", "requirement_id": "req-rating"},
                        ],
                        "interpretation_requirements": [cited, uncited],
                    },
                ),
            ),
        )

        result = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": "node:classify.options.prompt_template", "blob_id": blob.data["blob_id"]},
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is True, result.validation.errors
        requirements = result.updated_state.nodes[0].options["interpretation_requirements"]
        assert [(row["kind"], row["status"]) for row in requirements] == [
            ("llm_prompt_template", "pending"),
            ("pipeline_decision", "pending"),
        ]
        assert requirements[1]["user_term"] == "prompt_injection_shield_recommendation"
        sites = pending_execution_interpretation_sites(result.updated_state)
        assert not [site for site in sites if site.kind.value == "vague_term"]
        # The tool result names what the file superseded.
        assert list(result.data["superseded_review_ids"]) == ["req-rating", "req-tone"]

    def test_wiring_a_file_over_a_plain_prompt_retires_its_pending_vague_term(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="Replacement prompt")
        state = _inline_ref_state()
        node = state.nodes[0]
        pending = {
            "id": "req-tone",
            "kind": "vague_term",
            "user_term": "friendly",
            "draft": "warm",
            "status": "pending",
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        }
        state = replace(
            state,
            nodes=(replace(node, options={**node.options, "interpretation_requirements": [pending]}),),
        )

        result = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": "node:classify.options.prompt_template", "blob_id": blob.data["blob_id"]},
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is True, result.validation.errors
        requirements = result.updated_state.nodes[0].options["interpretation_requirements"]
        assert [(row["kind"], row["status"]) for row in requirements] == [
            ("llm_prompt_template", "pending"),
            ("pipeline_decision", "pending"),
        ]
        assert requirements[1]["user_term"] == "prompt_injection_shield_recommendation"

    def test_wiring_system_prompt_leaves_a_structured_prompt_intact(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="You are a careful assistant.")
        state = _inline_ref_state()
        node = state.nodes[0]
        parts = [{"kind": "text", "text": "Original structured prompt"}]
        state = replace(state, nodes=(replace(node, options={**node.options, "prompt_template_parts": parts}),))

        result = execute_tool(
            "wire_blob_inline_ref",
            {"field_path": "node:classify.options.system_prompt", "blob_id": blob.data["blob_id"]},
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is True, result.validation.errors
        options = result.updated_state.nodes[0].options
        assert [dict(part) for part in options["prompt_template_parts"]] == parts
        assert options["system_prompt"]["blob_ref"] == blob.data["blob_id"]

    def test_structured_prompt_patch_marker_refuses_without_mutation(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="Replacement prompt")
        state = _inline_ref_state()
        node = state.nodes[0]
        state = replace(
            state,
            nodes=(
                replace(node, options={**node.options, "prompt_template_parts": [{"kind": "text", "text": "Original structured prompt"}]}),
            ),
        )
        marker = {"blob_ref": blob.data["blob_id"], "mode": "inline_content", "sha256": blob.data["content_hash"]}

        result = execute_tool("patch_node_options", {"node_id": "classify", "patch": {"prompt_template": marker}}, state, _catalog())

        assert result.success is False
        assert result.updated_state is state
        assert result.validation.errors[0].error_code == "prompt_template_parts_required"
        assert "interpretation slots" in result.validation.errors[0].message
        assert "wire_blob_inline_ref on node:classify.options.prompt_template" in result.validation.errors[0].message

    @pytest.mark.parametrize(
        ("node_type", "overrides"),
        (
            ("gate", {"condition": "True", "routes": {"true": "classified", "false": "classified"}}),
            ("coalesce", {"branches": ("left", "right"), "policy": "require_all", "merge": "union", "on_success": "classified"}),
            ("row_union", {"input": "left", "branches": {"left": "left", "right": "right"}, "on_success": "unioned"}),
            ("queue", {"input": "structural"}),
        ),
    )
    def test_rejects_structural_node_without_runtime_plugin_options(
        self,
        blob_env: dict[str, Any],
        node_type: str,
        overrides: dict[str, Any],
    ) -> None:
        """A successful wire must survive into the canonical runtime dict.

        Structural nodes do not have plugin options in runtime YAML. Before
        this guard, gate/coalesce markers vanished during lowering while
        row_union/queue markers left an invalid state behind after the tool
        had already reported success.
        """
        blob = _create_blob(blob_env, content="structural-node marker")
        fields: dict[str, Any] = {
            "id": "structural",
            "node_type": node_type,
            "plugin": None,
            "input": "rows",
            "on_success": None,
            "on_error": None,
            "options": {},
            "condition": None,
            "routes": None,
            "fork_to": None,
            "branches": None,
            "policy": None,
            "merge": None,
        }
        state = replace(_inline_ref_state(), nodes=(NodeSpec(**{**fields, **overrides}),))

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "node:structural.options.payload",
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert result.updated_state.version == state.version
        assert result.updated_state.nodes[0].options == {}
        assert result.validation.errors[0].message == (
            "Inline blob references can only be wired into source, transform, aggregation, collector, or output plugin options."
        )

    def test_candidate_runs_canonical_review_invariant_before_publication(
        self,
        blob_env: dict[str, Any],
    ) -> None:
        blob = _create_blob(blob_env, content="replacement prompt")
        base = _inline_ref_state()
        node = base.nodes[0]
        state = replace(
            base,
            nodes=(
                replace(
                    node,
                    options={
                        **node.options,
                        INTERPRETATION_REQUIREMENTS_KEY: [
                            {
                                "id": "duplicate",
                                "kind": "vague_term",
                                "user_term": "alpha",
                                "draft": "first",
                                "status": "pending",
                                "event_id": None,
                                "accepted_value": None,
                                "accepted_artifact_hash": None,
                                "resolved_prompt_template_hash": None,
                            },
                            {
                                "id": "duplicate",
                                "kind": "pipeline_decision",
                                "user_term": "beta",
                                "draft": "sk-sensitive-wire-review",
                                "status": "pending",
                                "event_id": None,
                                "accepted_value": None,
                                "accepted_artifact_hash": None,
                                "resolved_prompt_template_hash": None,
                            },
                        ],
                    },
                ),
            ),
        )

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "node:classify.options.prompt_template",
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert result.validation.errors[0].error_code == "interpretation_requirements_invalid"
        assert "sk-sensitive-wire-review" not in result.validation.errors[0].message

    @pytest.mark.parametrize("field_path", ["source.options.endpoint_url", "output:main.options.endpoint_url"])
    def test_aws_s3_endpoint_url_field_is_rejected_without_mutating_state(
        self,
        blob_env: dict[str, Any],
        field_path: str,
    ) -> None:
        blob = _create_blob(blob_env, content="inline endpoint canary")
        state = _aws_s3_endpoint_state()

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": field_path,
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert result.updated_state.version == 5
        assert result.validation.errors[0].message == AWS_S3_ENDPOINT_URL_POLICY_ERROR
        assert blob.to_dict()["data"]["blob_id"] not in result.validation.errors[0].message

    def test_authors_marker_with_authoritative_pinned_hash(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="Pinned prompt")
        state = _inline_ref_state()

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "node:classify.options.prompt_template",
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is True
        marker = result.updated_state.nodes[0].options["prompt_template"]
        assert marker == {
            "blob_ref": blob.data["blob_id"],
            "mode": "inline_content",
            "sha256": blob.data["content_hash"],
        }

    def test_writes_source_and_output_paths_by_identity(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="inline replacement")
        state = _inline_ref_state()

        source_result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "source.options.schema.description",
                "blob_id": blob.data["blob_id"],
                "encoding": "latin-1",
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )
        output_result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "output:classified.options.header",
                "blob_id": blob.data["blob_id"],
            },
            source_result.updated_state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert source_result.success is True
        assert output_result.success is True
        assert "source" in source_result.updated_state.sources
        source_marker = source_result.updated_state.sources["source"].options["schema"]["description"]
        assert source_marker["encoding"] == "latin-1"
        assert output_result.updated_state.outputs[0].options["header"]["mode"] == "inline_content"

    def test_writes_named_source_paths_for_plural_source_yaml(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="orders prompt")

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "source:orders.options.schema.description",
                "blob_id": blob.data["blob_id"],
            },
            _named_sources_state(),
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is True
        marker = result.updated_state.sources["orders"].options["schema"]["description"]
        assert marker == {
            "blob_ref": blob.data["blob_id"],
            "mode": "inline_content",
            "sha256": blob.data["content_hash"],
        }
        pipeline_dict = generate_pipeline_dict(result.updated_state)
        assert pipeline_dict["sources"]["orders"]["options"]["schema"]["description"] == marker

    def test_rejects_pending_blob(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="pending")
        _mark_blob_pending(blob_env, blob.data["blob_id"])

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "node:classify.options.prompt_template",
                "blob_id": blob.data["blob_id"],
            },
            _inline_ref_state(),
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert "not ready" in result.validation.errors[0].message or "status" in result.validation.errors[0].message

    def test_rejects_llm_typed_disagreeing_hash(self, blob_env: dict[str, Any]) -> None:
        from elspeth.web.composer.protocol import ToolArgumentError

        blob = _create_blob(blob_env, content="hash source")
        with pytest.raises(ToolArgumentError):
            execute_tool(
                "wire_blob_inline_ref",
                {
                    "field_path": "node:classify.options.prompt_template",
                    "blob_id": blob.data["blob_id"],
                    "sha256_override": "b" * 64,
                },
                _inline_ref_state(),
                _catalog(),
                data_dir=blob_env["data_dir"],
                session_engine=blob_env["engine"],
                session_id=blob_env["session_id"],
                session_operation_context=blob_env["operation"],
                session_operation_authority=blob_env["authority"],
            )

    def test_rejects_llm_runtime_hash_field_path(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="forged prompt hash")
        state = _inline_ref_state()

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "node:classify.options.approved_prompt_artifact_hash",
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert "approved_prompt_artifact_hash" in result.validation.errors[0].message
        assert "runtime-owned" in result.validation.errors[0].message
        assert "field_path" in result.validation.errors[0].message
        assert "patch_node_options" in result.validation.errors[0].message
        assert "upsert_node" in result.validation.errors[0].message
        assert "retry wire_blob_inline_ref" not in result.validation.errors[0].message

    def test_rejects_llm_interpretation_requirements_field_path(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="forged review metadata")
        state = _inline_ref_state()

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "node:classify.options.interpretation_requirements",
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert "interpretation_requirements" in result.validation.errors[0].message
        assert "request_interpretation_review" in result.validation.errors[0].message
        assert "resolve_interpretation_event" not in result.validation.errors[0].message

    def test_rejects_non_llm_interpretation_requirements_field_path(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="forged review metadata")
        llm_state = _inline_ref_state()
        passthrough = replace(
            llm_state.nodes[0],
            plugin="passthrough",
            options={"schema": {"mode": "observed"}},
        )
        state = replace(llm_state, nodes=(passthrough,))

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "node:classify.options.interpretation_requirements",
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert "interpretation_requirements" in result.validation.errors[0].message
        assert "request_interpretation_review" in result.validation.errors[0].message
        assert "resolve_interpretation_event" not in result.validation.errors[0].message

    def test_rejects_source_interpretation_requirements_field_path(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="forged review metadata")
        state = _inline_ref_state()

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "source.options.interpretation_requirements",
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert "interpretation_requirements" in result.validation.errors[0].message
        assert "request_interpretation_review" in result.validation.errors[0].message
        assert "resolve_interpretation_event" not in result.validation.errors[0].message

    @pytest.mark.parametrize("field_name", sorted(_SERVER_OWNED_SOURCE_OPTION_KEYS))
    def test_rejects_source_server_owned_root_field_path(
        self,
        blob_env: dict[str, Any],
        field_name: str,
    ) -> None:
        blob = _create_blob(blob_env, content="forged source metadata")
        state = _inline_ref_state()

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": f"source.options.{field_name}",
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert field_name in result.validation.errors[0].message
        assert "set_source_from_blob" in result.validation.errors[0].message

    def test_rejects_output_interpretation_requirements_field_path(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="forged review metadata")
        state = _inline_ref_state()

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "output:classified.options.interpretation_requirements",
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert "interpretation_requirements" in result.validation.errors[0].message
        assert "request_interpretation_review" in result.validation.errors[0].message
        assert "resolve_interpretation_event" not in result.validation.errors[0].message

    def test_unrelated_wire_rejects_preexisting_output_interpretation_requirements(
        self,
        blob_env: dict[str, Any],
    ) -> None:
        blob = _create_blob(blob_env, content="replacement prompt")
        base = _inline_ref_state()
        output = base.outputs[0]
        state = replace(
            base,
            outputs=(
                replace(
                    output,
                    options={
                        **output.options,
                        INTERPRETATION_REQUIREMENTS_KEY: [
                            {
                                "poison": "sk-sensitive-output-review",
                            }
                        ],
                    },
                ),
            ),
        )

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "node:classify.options.prompt_template",
                "blob_id": blob.data["blob_id"],
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert result.validation.errors[0].error_code == "interpretation_requirements_invalid"
        assert "sk-sensitive-output-review" not in result.validation.errors[0].message

    def test_rejects_invalid_field_path(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="prompt")

        result = execute_tool(
            "wire_blob_inline_ref",
            {
                "field_path": "transforms[0].options.prompt_template",
                "blob_id": blob.data["blob_id"],
            },
            _inline_ref_state(),
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert "field_path" in result.validation.errors[0].message

    def test_rejects_unknown_encoding(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, content="prompt")

        from elspeth.web.composer.protocol import ToolArgumentError

        with pytest.raises(ToolArgumentError):
            execute_tool(
                "wire_blob_inline_ref",
                {
                    "field_path": "node:classify.options.prompt_template",
                    "blob_id": blob.data["blob_id"],
                    "encoding": "ascii",
                },
                _inline_ref_state(),
                _catalog(),
                data_dir=blob_env["data_dir"],
                session_engine=blob_env["engine"],
                session_id=blob_env["session_id"],
                session_operation_context=blob_env["operation"],
                session_operation_authority=blob_env["authority"],
            )


class TestSetSourceFromBlobMode:
    def test_rebind_preserves_trusted_existing_source_requirement_id(
        self,
        blob_env: dict[str, Any],
    ) -> None:
        blob = _create_blob(
            blob_env,
            filename="input.csv",
            mime_type="text/csv",
            content="name\nAda",
        )
        trusted_id = "trusted-source-review-id"
        requirement = {
            "id": trusted_id,
            "kind": "invented_source",
            "user_term": "trusted_source_assumption",
            "draft": "Review the source assumption.",
            "status": "pending",
            "event_id": None,
            "accepted_value": None,
            "accepted_artifact_hash": None,
            "resolved_prompt_template_hash": None,
        }
        base = _inline_ref_state()
        source = base.sources["source"]
        state = base.with_named_source(
            "source",
            replace(
                source,
                options={
                    **source.options,
                    INTERPRETATION_REQUIREMENTS_KEY: [requirement],
                },
            ),
        )

        result = execute_tool(
            "set_source_from_blob",
            {
                "blob_id": blob.data["blob_id"],
                "on_success": "rows",
                "options": {
                    "schema": {"mode": "observed"},
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "kind": requirement["kind"],
                            "user_term": requirement["user_term"],
                            "draft": requirement["draft"],
                        }
                    ],
                },
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success, result.to_dict()
        retained = result.updated_state.sources["source"].options[INTERPRETATION_REQUIREMENTS_KEY]
        assert retained[0]["id"] == trusted_id

    def test_source_blob_stager_rejects_different_kind_projecting_same_source_review_id(
        self,
        blob_env: dict[str, Any],
    ) -> None:
        blob = _create_blob(
            blob_env,
            filename="input.csv",
            mime_type="text/csv",
            content="name\nAda",
            llm_authored=True,
        )
        state = _empty_state()

        result = execute_tool(
            "set_source_from_blob",
            {
                "blob_id": blob.data["blob_id"],
                "on_success": "rows",
                "on_validation_failure": "discard",
                "options": {
                    "schema": {"mode": "observed"},
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "kind": "vague_term",
                            "user_term": "inline_source_data",
                            "draft": "sensitive-source-review",
                        }
                    ],
                },
            },
            state,
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is False
        assert result.updated_state is state
        assert result.validation.errors[0].error_code == "interpretation_requirements_invalid"
        assert "sensitive-source-review" not in result.validation.errors[0].message

    def test_set_source_from_blob_emits_explicit_bind_source_mode(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, filename="input.csv", mime_type="text/csv", content="name\nAda")

        result = execute_tool(
            "set_source_from_blob",
            {
                "blob_id": blob.data["blob_id"],
                "on_success": "rows",
                "on_validation_failure": "discard",
                "options": {"schema": {"mode": "observed"}},
            },
            _empty_state(),
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        assert result.success is True
        assert "source" in result.updated_state.sources
        marker = {key: result.updated_state.sources["source"].options[key] for key in ("blob_ref", "mode", "path")}
        assert marker["mode"] == "bind_source"
        shape = is_widened_blob_ref(marker)
        assert shape is not None
        assert shape.mode == "bind_source"
        assert shape.blob_id == UUID(blob.data["blob_id"])

    def test_bind_source_mode_is_stripped_from_engine_yaml(self, blob_env: dict[str, Any]) -> None:
        blob = _create_blob(blob_env, filename="input.csv", mime_type="text/csv", content="name\nAda")
        result = execute_tool(
            "set_source_from_blob",
            {
                "blob_id": blob.data["blob_id"],
                "on_success": "rows",
                "on_validation_failure": "discard",
                "options": {"schema": {"mode": "observed"}},
            },
            _empty_state(),
            _catalog(),
            data_dir=blob_env["data_dir"],
            session_engine=blob_env["engine"],
            session_id=blob_env["session_id"],
            session_operation_context=blob_env["operation"],
            session_operation_authority=blob_env["authority"],
        )

        pipeline = generate_pipeline_dict(result.updated_state)

        assert "blob_ref" not in pipeline["sources"]["source"]["options"]
        assert "mode" not in pipeline["sources"]["source"]["options"]


def test_tool_definitions_include_inline_blob_authoring_tools() -> None:
    definitions = {definition["name"]: definition for definition in get_tool_definitions()}

    assert "list_composer_blobs" in definitions
    assert definitions["list_composer_blobs"]["parameters"] == {
        "type": "object",
        "properties": {"offset": {"type": "integer", "minimum": 0, "maximum": 2**53 - 1}},
        "required": [],
        "additionalProperties": False,
    }
    assert "wire_blob_inline_ref" in definitions
    assert definitions["wire_blob_inline_ref"]["parameters"]["required"] == ["field_path", "blob_id"]
    assert definitions["wire_blob_inline_ref"]["parameters"]["additionalProperties"] is False
    assert definitions["delete_blob"]["parameters"]["additionalProperties"] is False


def test_set_nested_option_rejects_non_object_segment_collision() -> None:
    """A field_path segment that collides with an existing non-object value in the
    web-authored container must be rejected, never coerced into an object."""
    from elspeth.web.composer.tools.blobs import _set_nested_option

    with pytest.raises(ValueError, match=r"segment 'a' already exists and is not an object"):
        _set_nested_option({"a": 5}, ["a", "b"], "marker")


def test_set_nested_option_refuses_occupied_leaf_when_not_replacing() -> None:
    """YAML import re-binding fills an empty slot and never overwrites; the
    wire tool keeps its replace-in-place default."""
    from elspeth.web.composer.tools.blobs import _set_nested_option

    with pytest.raises(ValueError, match=r"leaf 'b' already holds a value"):
        _set_nested_option({"a": {"b": "kept"}}, ["a", "b"], "marker", replace_existing=False)
    assert _set_nested_option({"a": {"b": "old"}}, ["a", "b"], "marker") == {"a": {"b": "marker"}}
    assert _set_nested_option({}, ["a", "b"], "marker", replace_existing=False) == {"a": {"b": "marker"}}


def test_set_nested_option_binds_existing_list_query_without_changing_order() -> None:
    from elspeth.web.composer.tools.blobs import _set_nested_option

    options = {"queries": [{"name": "first", "template": "Original"}, {"name": "second", "template": "Other"}]}
    marker = {"blob_ref": "user-file"}
    updated = _set_nested_option(options, ["queries", "0", "template"], marker)
    assert updated == {"queries": [{"name": "first", "template": marker}, {"name": "second", "template": "Other"}]}


@pytest.mark.parametrize("position", ["-1", "00", "2", "two", "\u0661"])
def test_set_nested_option_rejects_invalid_list_positions(position: str) -> None:
    from elspeth.web.composer.tools.blobs import _set_nested_option

    options = {"queries": [{"template": "Original"}]}
    with pytest.raises(ValueError):
        _set_nested_option(options, ["queries", position, "template"], "Replacement")
    assert options == {"queries": [{"template": "Original"}]}


@pytest.mark.parametrize(
    ("options", "keys"),
    [
        ({"files": {}}, ["files", "v1", "2", "content"]),
        ({"files": {"v1": {}}}, ["files", "v1", "2"]),
        ({"queries": {"q": {}}}, ["queries", "0", "template"]),
        ({}, ["0"]),
    ],
)
def test_set_nested_option_never_creates_a_mapping_key_from_a_list_position(options: dict[str, Any], keys: list[str]) -> None:
    from elspeth.web.composer.tools.blobs import _set_nested_option

    original = deepcopy(options)
    with pytest.raises(ValueError, match="is a list position"):
        _set_nested_option(options, keys, "Replacement")
    assert options == original


def test_import_fills_only_vacant_list_positions() -> None:
    from elspeth.web.composer.tools.blobs import _set_nested_option

    options = {"columns": [None, "b"]}
    with pytest.raises(ValueError, match="already holds a value"):
        _set_nested_option(options, ["columns", "1"], "marker", replace_existing=False)
    assert _set_nested_option(options, ["columns", "0"], "marker", replace_existing=False) == {"columns": ["marker", "b"]}


def test_set_nested_option_does_not_overwrite_occupied_list_template_when_rebinding() -> None:
    from elspeth.web.composer.tools.blobs import _set_nested_option

    options = {"queries": [{"template": "Original"}]}
    with pytest.raises(ValueError, match="already holds a value"):
        _set_nested_option(options, ["queries", "0", "template"], "Replacement", replace_existing=False)
    assert options == {"queries": [{"template": "Original"}]}


def test_set_nested_option_rejects_empty_field_path() -> None:
    from elspeth.web.composer.tools.blobs import _set_nested_option

    with pytest.raises(ValueError, match=r"at least one \.options\.<field> segment"):
        _set_nested_option({}, [], "marker")


def test_state_options_reference_blob_crashes_on_non_str_blob_ref() -> None:
    """A present-but-non-str blob_ref in frozen state options is audited-state
    corruption: the reference guard must escalate, not read it as unbound."""
    from elspeth.contracts.errors import AuditIntegrityError
    from elspeth.web.composer.tools.blobs import _state_options_reference_blob

    with pytest.raises(AuditIntegrityError, match="non-str blob_ref"):
        _state_options_reference_blob(
            {"blob_ref": 7},
            "0be5905a-3e69-49a5-a8e9-9617b691c665",
            "blobs/session/file.csv",
            owner="source 'input'",
        )


def test_state_options_reference_blob_finds_nested_reference() -> None:
    from elspeth.web.composer.tools.blobs import _state_options_reference_blob

    blob_id = "0be5905a-3e69-49a5-a8e9-9617b691c665"
    options = {"outer": {"items": ({"blob_ref": blob_id},)}}
    assert _state_options_reference_blob(options, blob_id, "blobs/session/file.csv", owner="node 'n1'")


_GUARD_BLOB_ID = "0be5905a-3e69-49a5-a8e9-9617b691c665"
_GUARD_STORAGE_PATH = "blobs/session/file.csv"


def _state_options_reference(options: Mapping[str, Any]) -> bool:
    from elspeth.web.composer.tools.blobs import _state_options_reference_blob

    return _state_options_reference_blob(options, _GUARD_BLOB_ID, _GUARD_STORAGE_PATH, owner="source 'input'")


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param({"blob_id": _GUARD_BLOB_ID}, True, id="blob_id-top-level"),
        pytest.param({"custody": {"upload_blob_id": _GUARD_BLOB_ID}}, True, id="suffix-_blob_id-nested"),
        pytest.param({"provider_config": {"source_blob_id": _GUARD_BLOB_ID}}, True, id="suffix-_blob_id-provider-config"),
        pytest.param({"blob_id": "11111111-2222-3333-4444-555555555555"}, False, id="blob_id-other-blob"),
        pytest.param({"blob_identifier": _GUARD_BLOB_ID}, False, id="not-vocabulary-blob_identifier"),
        pytest.param({"blob_ids": [_GUARD_BLOB_ID]}, False, id="not-vocabulary-plural-scalar-list"),
        pytest.param({"blob_id": None}, False, id="blob_id-none-is-unbound"),
    ],
)
def test_state_options_reference_blob_recognises_blob_id_vocabulary(options: Mapping[str, Any], expected: bool) -> None:
    """``blob_id`` and ``*_blob_id`` are binding vocabulary for every other walker.

    Regression for elspeth-4f3cd4155b: the retention guard recognised only
    ``blob_ref``/``path``/``file``. A blob bound through the ``blob_id`` /
    ``*_blob_id`` custody vocabulary read as unbound
    here and became updatable/deletable under an accepted composition.
    Negative rows pin that the vocabulary is exact: a near-miss key is not
    a binding, and neither is the id as a bare list element.
    """
    assert _state_options_reference(options) is expected


_GUARD_BLOB_ID_UPPER = _GUARD_BLOB_ID.upper()
_INLINE_MARKER_UPPER = {
    "blob_ref": _GUARD_BLOB_ID_UPPER,
    "mode": "inline_content",
    "sha256": "0" * 64,
    "encoding": "utf-8",
}


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param({"blob_ref": _GUARD_BLOB_ID_UPPER}, True, id="blob_ref-upper"),
        pytest.param({"blob_id": _GUARD_BLOB_ID_UPPER}, True, id="blob_id-upper"),
        pytest.param({"custody": {"upload_blob_id": _GUARD_BLOB_ID_UPPER}}, True, id="suffix-_blob_id-upper"),
        pytest.param({"prompt": _INLINE_MARKER_UPPER}, True, id="nested-inline-marker-upper"),
        pytest.param({"path": f"blob:{_GUARD_BLOB_ID_UPPER}"}, True, id="blob-sentinel-upper"),
        pytest.param({"file": f"BLOB:{_GUARD_BLOB_ID}"}, False, id="sentinel-prefix-is-case-exact"),
        pytest.param({"blob_id": "not-a-uuid"}, False, id="unparseable-id-is-a-non-match"),
        pytest.param({"blob_ref": "{" + _GUARD_BLOB_ID + "}"}, False, id="braced-spelling-is-not-bindable"),
        pytest.param({"blob_ref": _GUARD_BLOB_ID.replace("-", "")}, False, id="unhyphenated-spelling-is-not-bindable"),
        pytest.param({"blob_id": _GUARD_BLOB_ID_UPPER.replace("0BE5", "1BE5")}, False, id="other-blob-upper"),
        pytest.param({"path": _GUARD_STORAGE_PATH.upper()}, False, id="storage-path-is-case-exact"),
    ],
)
def test_state_options_reference_blob_compares_ids_by_uuid_identity(options: Mapping[str, Any], expected: bool) -> None:
    """A bound blob is the same blob whichever hex case names it.

    Review finding A1 on elspeth-4f3cd4155b: ``is_widened_blob_ref`` accepts
    a ``blob_ref`` in either case (``_UUID_PATTERN`` is ``[0-9a-fA-F]``),
    prevalidation strips such a marker as a valid deferred field, and the
    runtime binds it through ``UUID(...)`` — so an upper-case marker the LLM
    authored IS bound, while the guard's exact string compare read it as
    unbound and let update/delete proceed with every test green. Fails on
    ffe3a8b2b, passes on the repair.

    The comparison admits exactly the variance the contract admits — hex
    case in the hyphenated form — and nothing more: a braced or unhyphenated
    spelling is rejected by ``is_widened_blob_ref`` and so can never be
    bound, the ``blob:`` prefix and the storage path are ordinary strings
    and stay case-exact, and a non-UUID string names no blob.
    """
    assert _state_options_reference(options) is expected


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param({"inputs": [[{"blob_ref": _GUARD_BLOB_ID}]]}, True, id="list-of-lists-mapping"),
        pytest.param({"inputs": ([({"path": _GUARD_STORAGE_PATH},)],)}, True, id="tuple-list-tuple-mapping"),
        pytest.param({"inputs": [["x", 1, None, {"nested": {"file": f"blob:{_GUARD_BLOB_ID}"}}]]}, True, id="scalars-then-deep-mapping"),
        pytest.param({"inputs": [[_GUARD_STORAGE_PATH]]}, False, id="bare-string-in-nested-list-is-not-a-binding"),
        pytest.param({"inputs": [[{"blob_ref": "11111111-2222-3333-4444-555555555555"}]]}, False, id="deep-other-blob"),
    ],
)
def test_state_options_reference_blob_descends_every_sequence_level(options: Mapping[str, Any], expected: bool) -> None:
    """Sequence recursion is unconditional and shape-dispatched at every depth.

    Regression for elspeth-4f3cd4155b: the walker descended one level into
    a list/tuple and only into mapping elements, so a binding inside a
    list of lists was invisible while the DB-side twin
    ``_option_value_references_blob`` recursed into every list child.
    """
    assert _state_options_reference(options) is expected


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"blob_id": 7}, id="blob_id-int"),
        pytest.param({"custody": {"upload_blob_id": ["not", "a", "str"]}}, id="suffix-_blob_id-list"),
        pytest.param({"inputs": [[{"source_blob_id": 3.5}]]}, id="deep-suffix-_blob_id-float"),
    ],
)
def test_state_options_reference_blob_crashes_on_non_str_blob_id_vocabulary(options: Mapping[str, Any]) -> None:
    """The same escalation ``blob_ref`` already had: a non-str binding value is
    audited-state corruption, and reading it as unbound would defeat the guard."""
    from elspeth.contracts.errors import AuditIntegrityError

    with pytest.raises(AuditIntegrityError, match=r"non-str [a-z_]*blob_id"):
        _state_options_reference(options)
