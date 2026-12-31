"""ARG_ERROR routing for patch_source_options / patch_node_options /
patch_output_options ToolArgumentError (Task 15 / Wave 4).

Rev-2 BLOCKER_A: promoted handlers MUST catch ``pydantic.ValidationError``
and re-raise as :class:`ToolArgumentError`.  The compose loop's
``ToolArgumentError`` handler at ``service.py:2480`` routes to ARG_ERROR.
A bare ``ValidationError`` escaping the handler hits ``service.py:2564``
(→ :class:`ComposerPluginCrashError`` → HTTP 500) — the wrong disposition
for Tier-3 input.

These tests pin the exception-class and ``__cause__`` chain for all three
merge-patch handlers, plus regression coverage for valid input, extra-field
rejection, and the uniformity of the ``patch`` field's Sensitive marker
against the persistence boundary.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.redaction import (
    MANIFEST,
    PatchNodeOptionsArgumentsModel,
    PatchOutputOptionsArgumentsModel,
    PatchSourceOptionsArgumentsModel,
    redact_tool_call_arguments,
)
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
)
from elspeth.web.composer.tools._common import ToolContext
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.interpretation_state import INTERPRETATION_REQUIREMENTS_KEY, PROMPT_TEMPLATE_PARTS_KEY
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.composer_tool_calls import call_declared_tool

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _option_shape_summary(*, scalar: int) -> dict[str, object]:
    return {
        "_option_shape": "mapping",
        "entry_count": scalar,
        "value_shape_counts": {
            "mapping": 0,
            "scalar": scalar,
            "sequence": 0,
            "set": 0,
        },
    }


def _ctx() -> ToolContext:
    """Trained-operator ToolContext over the real catalog.

    The Pydantic-validation tests reject the arguments before any catalog
    consumption, but the valid-dispatch tests reach the handler body, and
    every ``patch_*`` handler first resolves the STATE-held plugin through
    the request's policy view (elspeth-e405ad7cd2 R8-fix1). A ``MagicMock``
    catalog lists no plugins, so its trained-operator snapshot models a
    deployment with nothing installed and every patch is a
    ``plugin_not_installed`` rejection — the real catalog models the
    contract these states were written against.
    """
    catalog = create_catalog_service()
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return ToolContext(
        catalog=PolicyCatalogView.for_trained_operator(catalog, snapshot),
        plugin_snapshot=snapshot,
    )


def _empty_state() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _state_with_source(options: dict[str, Any] | None = None) -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="rows",
            options=options or {"path": "/tmp/data.csv", "schema": {"mode": "observed"}},
            on_validation_failure="discard",
        ),
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _state_with_node(node_id: str = "t1", options: dict[str, Any] | None = None) -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id=node_id,
                node_type="transform",
                plugin="uppercase",
                input="source_out",
                on_success="main",
                on_error="discard",
                options=options or {},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _state_with_llm_node(node_id: str = "llm1", options: dict[str, Any] | None = None) -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id=node_id,
                node_type="transform",
                plugin="llm",
                input="source_out",
                on_success="main",
                on_error="discard",
                options=options
                or {
                    "provider": "openrouter",
                    "model": "anthropic/claude-haiku-4.5",
                    "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                    "prompt_template": "Summarise {{ row.text }}.",
                    "required_input_fields": ["text"],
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
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _state_with_web_scrape_and_mapper() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id="fetch_pages",
                node_type="transform",
                plugin="web_scrape",
                input="rows",
                on_success="scraped_rows",
                on_error="discard",
                options={
                    "schema": {"mode": "observed"},
                    "url_field": "url",
                    "content_field": "content",
                    "fingerprint_field": "content_fingerprint",
                    "http": {
                        "abuse_contact": "noreply@dta.gov.au",
                        "scraping_reason": "DTA technical demonstration",
                        "allowed_hosts": "public_only",
                    },
                },
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
            NodeSpec(
                id="drop_raw_html",
                node_type="transform",
                plugin="field_mapper",
                input="scraped_rows",
                on_success="clean_rows",
                on_error="discard",
                options={
                    "schema": {"mode": "observed"},
                    "mapping": {"url": "url", "content": "content"},
                    "select_only": False,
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
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def _state_with_output(sink_name: str = "out1", options: dict[str, Any] | None = None) -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(
            OutputSpec(
                name=sink_name,
                plugin="csv",
                options=options or {"path": "/tmp/out.csv", "schema": {"mode": "observed"}},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


# ---------------------------------------------------------------------------
# patch_source_options
# ---------------------------------------------------------------------------


class TestPromotePatchSourceOptionsArgErrorRouting:
    """Validates ARG_ERROR routing for bad patch_source_options arguments."""

    def test_empty_arguments_raise_tool_argument_error(self) -> None:
        """Missing required 'patch' field triggers ToolArgumentError."""
        state = _state_with_source()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_source_options", {}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_patch_not_dict_raises_tool_argument_error(self) -> None:
        """Non-dict patch value rejected by Pydantic model before handler logic."""
        state = _state_with_source()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_source_options", {"patch": "not-a-dict"}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_patch_none_raises_tool_argument_error(self) -> None:
        """None patch is not a valid dict."""
        state = _state_with_source()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_source_options", {"patch": None}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_extra_field_raises_tool_argument_error(self) -> None:
        """extra='forbid' on the model rejects stray fields at Tier-3."""
        state = _state_with_source()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool(
                "patch_source_options",
                {"patch": {"path": "/b"}, "node_id": "stray"},
                state,
                _ctx(),
            )
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_valid_arguments_dispatch_normally(self) -> None:
        """Valid patch dict succeeds when state has a source."""
        state = _state_with_source({"path": "/a", "schema": {"mode": "observed"}})
        result = call_declared_tool("patch_source_options", {"patch": {"path": "/b"}}, state, _ctx())
        assert result.success is True
        assert result.updated_state.sources["source"].options["path"] == "/b"

    def test_manifest_entry_is_type_driven(self) -> None:
        assert "patch_source_options" in MANIFEST
        assert MANIFEST["patch_source_options"].argument_model is PatchSourceOptionsArgumentsModel

    def test_redact_collapses_patch_to_string_summary(self) -> None:
        """The Sensitive marker on 'patch' collapses the dict to a string via
        the summarizer — the raw ``dict`` value is not persisted as-is.

        The shared option summarizer serialises a shape-only view of the dict.
        The key contract is that the field's value TYPE changes from ``dict``
        to ``str`` at the persistence boundary — the raw LLM-supplied object
        and scalar values never enter ``chat_messages.tool_calls``.
        """
        raw_args = {"patch": {"api_key": "secret-ref", "path": "/data/in.csv"}}
        redacted = redact_tool_call_arguments(
            "patch_source_options",
            raw_args,
            telemetry=NoopRedactionTelemetry(),
        )
        # The patch key is present in the redacted output.
        assert "patch" in redacted
        # The summarizer collapses the dict to a string, not a nested dict.
        assert isinstance(redacted["patch"], str), "patch field should be a string summary, not a raw dict"
        assert json.loads(redacted["patch"]) == _option_shape_summary(scalar=2)
        assert "secret-ref" not in redacted["patch"]
        assert "/data/in.csv" not in redacted["patch"]


# ---------------------------------------------------------------------------
# patch_node_options
# ---------------------------------------------------------------------------


class TestPromotePatchNodeOptionsArgErrorRouting:
    """Validates ARG_ERROR routing for bad patch_node_options arguments."""

    def test_empty_arguments_raise_tool_argument_error(self) -> None:
        """Missing both required fields triggers ToolArgumentError."""
        state = _state_with_node()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_node_options", {}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_missing_patch_raises_tool_argument_error(self) -> None:
        """node_id alone is insufficient; patch is required."""
        state = _state_with_node()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_node_options", {"node_id": "t1"}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_missing_node_id_raises_tool_argument_error(self) -> None:
        """patch alone is insufficient; node_id is required."""
        state = _state_with_node()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_node_options", {"patch": {"field": "x"}}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_patch_not_dict_raises_tool_argument_error(self) -> None:
        """Non-dict patch value rejected by Pydantic model."""
        state = _state_with_node()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_node_options", {"node_id": "t1", "patch": 42}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_node_id_not_str_raises_tool_argument_error(self) -> None:
        """Non-string node_id rejected by Pydantic model."""
        state = _state_with_node()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_node_options", {"node_id": 99, "patch": {}}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_extra_field_raises_tool_argument_error(self) -> None:
        """extra='forbid' rejects stray fields at Tier-3."""
        state = _state_with_node()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool(
                "patch_node_options",
                {"node_id": "t1", "patch": {}, "sink_name": "stray"},
                state,
                _ctx(),
            )
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_valid_arguments_dispatch_normally(self) -> None:
        """Valid Pydantic args reach the handler body (no ToolArgumentError).

        This test class pins ARG_ERROR routing — i.e., that valid args do
        NOT raise :class:`ToolArgumentError` and instead reach the handler
        body. The handler's downstream prevalidation step rejects the
        placeholder ``"uppercase"`` plugin name (see ``_state_with_node``)
        with a structured ``rejected_mutation`` ValidationEntry, which is
        the expected behaviour for unknown plugins — but that rejection
        is a separate concern owned by the prevalidation test suite.

        Here we only assert that dispatch reached the handler: a
        :class:`ToolResult` came back rather than a propagated
        :class:`ToolArgumentError`. Mutation success on real plugins is
        covered by the source/output variants of this test which use
        real plugin names.
        """
        from elspeth.web.composer.tools import ToolResult

        state = _state_with_node("t1", {"field": "old"})
        result = call_declared_tool("patch_node_options", {"node_id": "t1", "patch": {"field": "new"}}, state, _ctx())
        assert isinstance(result, ToolResult)

    def test_llm_patch_restores_prompt_template_review_requirement(self) -> None:
        """Patching LLM options must not remove the Class 3 prompt gate."""
        state = _state_with_llm_node(
            options={
                "provider": "openrouter",
                "model": "anthropic/claude-haiku-4.5",
                "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                "prompt_template": "Old {{ row.text }}.",
                "required_input_fields": ["text"],
                "schema": {"mode": "observed"},
                # The pre-existing vague_term must be WIRED (an unwired pending
                # vague_term is rejected by the review contract): the parts ref
                # survives the structured prompt patch, so the copied-forward row
                # stays resolvable in the patched state.
                PROMPT_TEMPLATE_PARTS_KEY: [
                    {"kind": "text", "text": "Old "},
                    {"kind": "interpretation_ref", "requirement_id": "vague"},
                    {"kind": "text", "text": " {{ row.text }}."},
                ],
                INTERPRETATION_REQUIREMENTS_KEY: [
                    {
                        "id": "vague",
                        "kind": "vague_term",
                        "user_term": "summary",
                        "status": "pending",
                        "draft": "short summary",
                        "event_id": None,
                        "accepted_value": None,
                        "accepted_artifact_hash": None,
                        "resolved_prompt_template_hash": None,
                    }
                ],
            }
        )

        result = call_declared_tool(
            "patch_node_options",
            {
                "node_id": "llm1",
                "patch": {
                    "prompt_template": "New pending interpretation {{ row.text }}.",
                    PROMPT_TEMPLATE_PARTS_KEY: [
                        {"kind": "text", "text": "New "},
                        {"kind": "interpretation_ref", "requirement_id": "vague"},
                        {"kind": "text", "text": " {{ row.text }}."},
                    ],
                },
            },
            state,
            _ctx(),
        )

        assert result.success is True, result.data
        assert result.updated_state.nodes[0].options["prompt_template"].startswith("New ")
        assert "{{ row.text }}" in result.updated_state.nodes[0].options["prompt_template"]
        requirements = result.updated_state.nodes[0].options[INTERPRETATION_REQUIREMENTS_KEY]
        # The composite LLM-review auto-stager attaches every default
        # gate; ``vague_term`` was pre-existing and copied forward, the
        # prompt template gate was added (the patched field), and the
        # model-choice gate was added because the node already has a
        # non-empty ``options.model``.
        assert [requirement["kind"] for requirement in requirements] == [
            "vague_term",
            "llm_prompt_template",
            "llm_model_choice",
        ]
        assert requirements[1]["user_term"] == "llm_prompt_template:llm1"
        assert requirements[1]["draft"] == result.updated_state.nodes[0].options["prompt_template"]
        assert requirements[2]["user_term"] == "llm_model_choice:llm1"
        assert requirements[2]["draft"] == "anthropic/claude-haiku-4.5"

    def test_patch_rejects_unreviewed_drop_of_web_scrape_raw_fields(self) -> None:
        """A patch cannot create raw-field cleanup without the pipeline decision gate."""
        result = call_declared_tool(
            "patch_node_options",
            {
                "node_id": "drop_raw_html",
                "patch": {
                    "mapping": {"url": "url"},
                    "select_only": True,
                },
            },
            _state_with_web_scrape_and_mapper(),
            _ctx(),
        )

        assert result.success is False
        assert "drop_raw_html_fields" in result.validation.errors[0].message
        assert "pipeline_decision" in result.validation.errors[0].message

    def test_patch_rejects_raw_cleanup_review_on_non_cleanup_node(self) -> None:
        """A raw-cleanup review belongs on the mapper that implements the drop."""
        state = CompositionState(
            source=None,
            nodes=(
                NodeSpec(
                    id="fetch_pages",
                    node_type="transform",
                    plugin="web_scrape",
                    input="rows",
                    on_success="scraped_rows",
                    on_error="discard",
                    options={
                        "schema": {"mode": "observed"},
                        "url_field": "url",
                        "content_field": "content",
                        "fingerprint_field": "content_fingerprint",
                    },
                    condition=None,
                    routes=None,
                    fork_to=None,
                    branches=None,
                    policy=None,
                    merge=None,
                ),
                NodeSpec(
                    id="identify_primary_colours",
                    node_type="transform",
                    plugin="llm",
                    input="scraped_rows",
                    on_success="coloured_rows",
                    on_error="discard",
                    options={
                        "provider": "openrouter",
                        "model": "anthropic/claude-haiku-4.5",
                        "api_key": {"secret_ref": "OPENROUTER_API_KEY"},
                        "prompt_template": "Read {{ row.content }}.",
                        "required_input_fields": ["content"],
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
            outputs=(),
            metadata=PipelineMetadata(),
            version=1,
        )

        result = call_declared_tool(
            "patch_node_options",
            {
                "node_id": "identify_primary_colours",
                "patch": {
                    INTERPRETATION_REQUIREMENTS_KEY: [
                        {
                            "kind": "pipeline_decision",
                            "user_term": "drop_raw_html_fields",
                            "draft": "Drop the scraped raw HTML and fingerprint fields before saving the JSON output.",
                        }
                    ]
                },
            },
            state,
            _ctx(),
        )

        assert result.success is False
        assert "raw-html cleanup decision" in result.validation.errors[0].message
        assert "must be implemented by a field_mapper" in result.validation.errors[0].message

    def test_manifest_entry_is_type_driven(self) -> None:
        assert "patch_node_options" in MANIFEST
        assert MANIFEST["patch_node_options"].argument_model is PatchNodeOptionsArgumentsModel

    def test_redact_collapses_patch_to_string_summary(self) -> None:
        """The Sensitive marker on 'patch' collapses the dict to a string via
        the summarizer.  ``node_id`` is non-sensitive and passes through verbatim.
        """
        raw_args = {"node_id": "t1", "patch": {"api_key": "secret-ref", "prompt_template": "prompt-text"}}
        redacted = redact_tool_call_arguments(
            "patch_node_options",
            raw_args,
            telemetry=NoopRedactionTelemetry(),
        )
        assert "patch" in redacted
        # The summarizer collapses the dict to a string, not a nested dict.
        assert isinstance(redacted["patch"], str), "patch field should be a string summary, not a raw dict"
        assert json.loads(redacted["patch"]) == _option_shape_summary(scalar=2)
        assert "secret-ref" not in redacted["patch"]
        assert "prompt-text" not in redacted["patch"]
        # node_id is non-sensitive — passes through verbatim
        assert redacted.get("node_id") == "t1"


# ---------------------------------------------------------------------------
# patch_output_options
# ---------------------------------------------------------------------------


class TestPromotePatchOutputOptionsArgErrorRouting:
    """Validates ARG_ERROR routing for bad patch_output_options arguments."""

    def test_empty_arguments_raise_tool_argument_error(self) -> None:
        """Missing both required fields triggers ToolArgumentError."""
        state = _state_with_output()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_output_options", {}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_missing_patch_raises_tool_argument_error(self) -> None:
        """sink_name alone is insufficient; patch is required."""
        state = _state_with_output()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_output_options", {"sink_name": "out1"}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_missing_sink_name_raises_tool_argument_error(self) -> None:
        """patch alone is insufficient; sink_name is required."""
        state = _state_with_output()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_output_options", {"patch": {"path": "/x"}}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_patch_not_dict_raises_tool_argument_error(self) -> None:
        """Non-dict patch value rejected by Pydantic model."""
        state = _state_with_output()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_output_options", {"sink_name": "out1", "patch": "x"}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_sink_name_not_str_raises_tool_argument_error(self) -> None:
        """Non-string sink_name rejected by Pydantic model."""
        state = _state_with_output()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool("patch_output_options", {"sink_name": 123, "patch": {}}, state, _ctx())
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_extra_field_raises_tool_argument_error(self) -> None:
        """extra='forbid' rejects stray fields at Tier-3."""
        state = _state_with_output()
        with pytest.raises(ToolArgumentError) as exc_info:
            call_declared_tool(
                "patch_output_options",
                {"sink_name": "out1", "patch": {}, "node_id": "stray"},
                state,
                _ctx(),
            )
        assert isinstance(exc_info.value.__cause__, PydanticValidationError)

    def test_valid_arguments_dispatch_normally(self) -> None:
        """Valid sink_name + patch dict succeeds when output exists in state."""
        state = _state_with_output(
            "out1",
            {"path": "/tmp/out.csv", "schema": {"mode": "observed"}},
        )
        result = call_declared_tool(
            "patch_output_options",
            {"sink_name": "out1", "patch": {"encoding": "utf-8"}},
            state,
            _ctx(),
        )
        assert result.success is True

    def test_manifest_entry_is_type_driven(self) -> None:
        assert "patch_output_options" in MANIFEST
        assert MANIFEST["patch_output_options"].argument_model is PatchOutputOptionsArgumentsModel

    def test_redact_collapses_patch_to_string_summary(self) -> None:
        """The Sensitive marker on 'patch' collapses the dict to a string via
        the summarizer.  ``sink_name`` is non-sensitive and passes through verbatim.
        """
        raw_args = {"sink_name": "out1", "patch": {"api_key": "secret-ref", "path": "/private/out.json"}}
        redacted = redact_tool_call_arguments(
            "patch_output_options",
            raw_args,
            telemetry=NoopRedactionTelemetry(),
        )
        assert "patch" in redacted
        # The summarizer collapses the dict to a string, not a nested dict.
        assert isinstance(redacted["patch"], str), "patch field should be a string summary, not a raw dict"
        assert json.loads(redacted["patch"]) == _option_shape_summary(scalar=2)
        assert "secret-ref" not in redacted["patch"]
        assert "/private/out.json" not in redacted["patch"]
        # sink_name is non-sensitive — passes through verbatim
        assert redacted.get("sink_name") == "out1"


# ---------------------------------------------------------------------------
# Queue fan-in through patch_node_options (elspeth-a5b86149d4 /
# elspeth-6421ffa028). patch_node_options is the third canonical mutation
# boundary: it must accept a description edit and reject any patch that would
# break the intrinsic queue contract, leaving state atomically unchanged.
# ---------------------------------------------------------------------------


def _state_with_queue_node(options: dict[str, Any] | None = None) -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(
            NodeSpec(
                id="inbound",
                node_type="queue",
                plugin=None,
                input="inbound",
                on_success=None,
                on_error=None,
                options=options if options is not None else {"description": "orig"},
                condition=None,
                routes=None,
                fork_to=None,
                branches=None,
                policy=None,
                merge=None,
            ),
        ),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


class TestPatchNodeOptionsQueue:
    def test_patch_accepts_description(self) -> None:
        state = _state_with_queue_node({"description": "orig"})
        result = call_declared_tool(
            "patch_node_options",
            {"node_id": "inbound", "patch": {"description": "orders and refunds interleave here"}},
            state,
            _ctx(),
        )
        assert result.success is True
        queue = next(n for n in result.updated_state.nodes if n.id == "inbound")
        assert dict(queue.options) == {"description": "orders and refunds interleave here"}

    def test_patch_rejects_unknown_key_atomically(self) -> None:
        state = _state_with_queue_node({"description": "orig"})
        result = call_declared_tool(
            "patch_node_options",
            {"node_id": "inbound", "patch": {"priority": "high"}},
            state,
            _ctx(),
        )
        assert result.success is False
        assert result.updated_state.version == state.version
        queue = next(n for n in result.updated_state.nodes if n.id == "inbound")
        assert dict(queue.options) == {"description": "orig"}

    def test_patch_rejects_non_string_description_atomically(self) -> None:
        state = _state_with_queue_node({"description": "orig"})
        result = call_declared_tool(
            "patch_node_options",
            {"node_id": "inbound", "patch": {"description": 123}},
            state,
            _ctx(),
        )
        assert result.success is False
        assert result.updated_state.version == state.version
        queue = next(n for n in result.updated_state.nodes if n.id == "inbound")
        assert dict(queue.options) == {"description": "orig"}
