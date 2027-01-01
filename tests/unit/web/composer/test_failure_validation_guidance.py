"""Tests for inline ``validation_guidance`` on failed freeform mutations.

The closed repair catalogue reached only the planner surface: its redacted
rejection feedback resolves each ``error_code`` through
``explain_validation_code`` (``pipeline_planner._allowlisted_candidate_feedback``),
while the freeform tool loop shipped a bare code and left the model to spend a
turn on ``explain_validation_error`` to learn the fix. Live session 891b7b1e
burned exactly that turn on ``no_source_configured`` (elspeth-5ff149dc4e).
The current set-pipeline argument contract rejects a null source at the schema
boundary, so the functional rejection below uses a schema-valid source whose
options fail plugin validation.

``ToolResult.validation_guidance`` closes that gap the same way
``plugin_schemas`` closed the option-shape one: a failed MUTATION carries the
catalogue's ``(explanation, suggested_fix)`` for every resolvable code, plus
the explain-tool pointer when an exact lookup can expand the remaining entries.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from elspeth.composer_mcp.server import create_server
from elspeth.contracts.composer_audit import ToolArgumentErrorCategory
from elspeth.contracts.composer_planner_audit import ComposerPlannerCode
from elspeth.web.catalog.policy_view import PolicyCatalogView
from elspeth.web.catalog.protocol import CatalogService
from elspeth.web.composer.error_codes import NON_EMITTING_REGISTERED_ERROR_CODES, REGISTERED_ERROR_CODES
from elspeth.web.composer.redaction import redact_tool_call_response
from elspeth.web.composer.redaction_telemetry import NoopRedactionTelemetry
from elspeth.web.composer.state import (
    CompositionState,
    PipelineMetadata,
    ValidationEntry,
    ValidationSummary,
)
from elspeth.web.composer.tools import generation
from elspeth.web.composer.tools._common import ToolContext, ToolResult
from elspeth.web.composer.tools._dispatch import finalize_tool_result
from elspeth.web.composer.tools.generation import (
    EXPLAIN_TOOL_GUIDANCE,
    build_validation_guidance,
    explain_validation_code,
)
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot
from tests.helpers.tool_calls import execute_tool as _strict_execute_tool
from tests.unit.composer_mcp.test_call_tool_audit import _call_handler
from tests.unit.web.composer.test_tools import _mock_catalog


def test_only_the_shared_discovery_code_crosses_the_planner_and_public_registries() -> None:
    assert REGISTERED_ERROR_CODES.intersection(code.value for code in ComposerPlannerCode) == {"discovery_no_gain"}
    assert ComposerPlannerCode.DISCOVERY_NO_GAIN.value in NON_EMITTING_REGISTERED_ERROR_CODES
    assert ToolArgumentErrorCategory.DISCOVERY_ONLY.value not in NON_EMITTING_REGISTERED_ERROR_CODES
    assert all(code == code.lower() for code in REGISTERED_ERROR_CODES)


def _trained_context(view: PolicyCatalogView, snapshot: PluginAvailabilitySnapshot) -> ToolContext:
    return ToolContext(catalog=view, plugin_snapshot=snapshot)


def _empty_state() -> CompositionState:
    return CompositionState(
        source=None,
        nodes=(),
        edges=(),
        outputs=(),
        metadata=PipelineMetadata(),
        version=1,
    )


def execute_tool(
    tool_name: str,
    arguments: dict[str, Any],
    state: CompositionState,
    catalog: CatalogService,
    **kwargs: Any,
) -> Any:
    """Invoke the strict dispatcher through an explicit test trust boundary."""
    snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
    return _strict_execute_tool(
        tool_name,
        arguments,
        state,
        PolicyCatalogView.for_trained_operator(catalog, snapshot),
        plugin_snapshot=snapshot,
        **kwargs,
    )


def _invalid_source_options_set_pipeline(catalog: CatalogService) -> dict[str, Any]:
    """Reach semantic rejection through a schema-valid set-pipeline call."""
    result = execute_tool(
        "set_pipeline",
        {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"path": 123},
                "on_validation_failure": "discard",
            },
            "nodes": [],
            "edges": [],
            "outputs": [],
        },
        _empty_state(),
        catalog,
    )
    payload: dict[str, Any] = result.to_dict()
    assert result.success is False, payload
    return payload


def test_set_pipeline_refuses_a_pluginless_transform_at_the_mutation_boundary() -> None:
    result = execute_tool(
        "set_pipeline",
        {
            "source": {
                "plugin": "csv",
                "on_success": "rows",
                "options": {"path": "input.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "discard",
            },
            "nodes": [{"id": "step", "node_type": "transform", "input": "rows", "on_success": "done", "on_error": "discard"}],
            "edges": [],
            "outputs": [],
        },
        _empty_state(),
        _mock_catalog(),
    )

    error = next(entry for entry in result.validation.errors if entry.rejected_component == "node:step")
    assert result.success is False
    assert error.error_code == "transform_missing_plugin"
    assert result.updated_state.version == 1


@pytest.mark.asyncio
async def test_mcp_upsert_can_explain_the_pluginless_transform_error(tmp_path: Path) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    opened = await _call_handler(server.request_handlers, "new_session", {"name": "Validation guidance"})
    assert json.loads(opened.root.content[0].text)["success"]
    upserted = await _call_handler(
        server.request_handlers,
        "upsert_node",
        {"id": "pluginless", "node_type": "transform", "input": "rows", "on_success": "out", "on_error": "discard"},
    )
    rejection = json.loads(upserted.root.content[0].text)
    assert rejection["success"] is False
    error = next(entry for entry in rejection["validation"]["errors"] if entry.get("rejected_component") == "node:pluginless")
    assert error["component"] == "rejected_mutation"
    code = error["error_code"]
    assert code == "transform_missing_plugin"
    guidance = rejection["validation_guidance"]
    assert code not in guidance["codes"]
    assert guidance["explain_tool"] == EXPLAIN_TOOL_GUIDANCE

    explained = await _call_handler(server.request_handlers, "explain_validation_error", {"error_text": code})
    assert not explained.root.isError
    data = json.loads(explained.root.content[0].text)["data"]
    assert data.get("error_code") == code, data["explanation"]
    assert "transform" in data["explanation"].lower() and "plugin" in data["explanation"].lower()


@pytest.mark.asyncio
async def test_mcp_clear_source_can_explain_the_resulting_transform_error(tmp_path: Path) -> None:
    server = create_server(create_catalog_service(), tmp_path, runtime_preflight=None, runtime_preflight_settings_hash=None)
    await _call_handler(server.request_handlers, "new_session", {"name": "Validation guidance"})
    upserted = await _call_handler(
        server.request_handlers,
        "upsert_node",
        {
            "id": "step",
            "node_type": "transform",
            "plugin": "passthrough",
            "input": "rows",
            "on_success": "out",
            "on_error": "discard",
            "options": {"schema": {"mode": "observed"}},
        },
    )
    assert json.loads(upserted.root.content[0].text)["success"]
    cleared = await _call_handler(server.request_handlers, "clear_source", {})
    rejection = json.loads(cleared.root.content[0].text)
    code = next(entry["error_code"] for entry in rejection["validation"]["errors"] if entry["component"] == "node:step")
    assert code in rejection["validation_guidance"]["codes"]
    explained = await _call_handler(server.request_handlers, "explain_validation_error", {"error_text": code})
    assert json.loads(explained.root.content[0].text)["data"]["error_code"] == code


def test_every_code_emitted_by_guidance_has_a_named_explanation() -> None:
    catalog = _mock_catalog()
    state = _empty_state()
    assert NON_EMITTING_REGISTERED_ERROR_CODES <= REGISTERED_ERROR_CODES
    unadvertised = []
    unexplained = []
    for code in sorted(REGISTERED_ERROR_CODES):
        guidance = build_validation_guidance((code,))
        assert guidance is not None
        advertised = code in guidance["codes"] or "explain_tool" in guidance
        named = execute_tool("explain_validation_error", {"error_text": code}, state, catalog)
        if code in NON_EMITTING_REGISTERED_ERROR_CODES:
            assert not advertised
            assert "error_code" not in named.data
            continue
        if not named.success or named.data.get("error_code") != code:
            unexplained.append(code)
        if not advertised:
            unadvertised.append(code)
    assert not unexplained, f"Emittable codes without an exact explanation: {unexplained}"
    assert not unadvertised, f"Emittable codes unavailable through guidance: {unadvertised}"
    inline_codes = {code for code, _ in generation.validation_guidance_items()}
    assert not inline_codes.intersection(generation.EXACT_VALIDATION_EXPLANATION_FACTS)
    assert (
        inline_codes | generation.EXACT_VALIDATION_EXPLANATION_FACTS.keys() == REGISTERED_ERROR_CODES - NON_EMITTING_REGISTERED_ERROR_CODES
    )


def test_registry_coverage_detects_a_missing_explanation(monkeypatch: pytest.MonkeyPatch) -> None:
    facts = dict(generation.EXACT_VALIDATION_EXPLANATION_FACTS)
    del facts["transform_missing_plugin"]
    monkeypatch.setattr(generation, "EXACT_VALIDATION_EXPLANATION_FACTS", facts)
    with pytest.raises(AssertionError, match=r"Emittable codes without an exact explanation: .*transform_missing_plugin"):
        test_every_code_emitted_by_guidance_has_a_named_explanation()


class TestFreeformRejectionCarriesCataloguedRepairText:
    def test_invalid_source_options_carry_the_catalogued_fix(self) -> None:
        """The production symptom: the rejection now ships its own repair text."""
        payload = _invalid_source_options_set_pipeline(_mock_catalog())

        assert [entry.get("error_code") for entry in payload["validation"]["errors"]] == ["plugin_options_invalid"]
        guidance = payload["validation_guidance"]["codes"]["plugin_options_invalid"]
        explanation, suggested_fix = explain_validation_code("plugin_options_invalid")
        assert guidance == {"explanation": explanation, "suggested_fix": suggested_fix}

    def test_a_fully_enriched_rejection_does_not_advertise_the_explain_tool(self) -> None:
        """Every code resolved, so the call would return byte-equivalent text.

        Advertising it there costs a provider turn to re-read guidance already
        in the context (elspeth-41b406c9fc).
        """
        payload = _invalid_source_options_set_pipeline(_mock_catalog())

        assert "explain_tool" not in payload["validation_guidance"]

    def test_plugin_repair_preserves_explicit_requirements_and_reports_capability_gaps(self) -> None:
        payload = _invalid_source_options_set_pipeline(_mock_catalog())
        suggested_fix = payload["validation_guidance"]["codes"]["plugin_options_invalid"]["suggested_fix"]

        assert "Preserve the user's explicit names, values, types and interface requirements" in suggested_fix
        assert "capability gap" in suggested_fix
        assert "value the user supplied for this deployment or ask for it" in suggested_fix
        assert "validation.errors[].message" in suggested_fix
        assert "Apply exactly what 'detail' names" not in suggested_fix

    def test_a_successful_mutation_carries_no_guidance_key(self) -> None:
        catalog = _mock_catalog()
        result = execute_tool(
            "set_metadata",
            {"patch": {"name": "demo"}},
            _empty_state(),
            catalog,
        )
        payload = result.to_dict()
        assert result.success is True, payload
        assert "validation_guidance" not in payload


class TestValidationGuidanceBuilder:
    def test_named_on_request_code_earns_the_explain_tool_pointer(self) -> None:
        guidance = build_validation_guidance(["no_source_configured", "transform_missing_plugin"])

        assert guidance is not None
        assert set(guidance["codes"]) == {"no_source_configured"}
        assert guidance["explain_tool"] == EXPLAIN_TOOL_GUIDANCE

    def test_codeless_entry_does_not_suppress_the_explain_tool(self) -> None:
        guidance = build_validation_guidance([None, "transform_missing_plugin"])

        assert guidance is not None
        assert "explain_tool" in guidance

    def test_codeless_entries_do_not_earn_the_explain_tool(self) -> None:
        assert build_validation_guidance([None]) == {"codes": {}}

    @pytest.mark.parametrize("unresolved", ["code_the_catalogue_does_not_know", *sorted(NON_EMITTING_REGISTERED_ERROR_CODES)])
    def test_unresolvable_code_suppresses_the_explain_tool(self, unresolved: str) -> None:
        guidance = build_validation_guidance(["no_source_configured", "transform_missing_plugin", unresolved])

        assert guidance is not None
        assert set(guidance["codes"]) == {"no_source_configured"}
        assert "explain_tool" not in guidance

    def test_no_entries_yields_no_payload(self) -> None:
        assert build_validation_guidance([]) is None

    def test_repeated_code_costs_the_text_once(self) -> None:
        guidance = build_validation_guidance(["no_sinks_configured", "no_sinks_configured"])

        assert guidance is not None
        assert list(guidance["codes"]) == ["no_sinks_configured"]
        assert "explain_tool" not in guidance

    def test_every_value_is_verbatim_catalogue_text(self) -> None:
        """The field carries STATIC catalogue text and nothing else.

        ``_augment_with_expected_hint`` is the live temptation, since the
        explain TOOL applies it. It must not be applied here: the mapping is
        keyed BY error_code, so one entry serves every error sharing that
        code, and a spliced per-entry message span would make N colliding
        entries whose text depended on visit order.

        Custody is NOT the reason — the field is ``_SafeResponseEnvelope`` in
        the redaction manifest and collapses to ``<redacted-response-mapping>``
        on persist, just as ``message`` does.
        """
        codes = [
            "no_source_configured",
            "no_sinks_configured",
            "unknown_node_type",
            "duplicate_node_id",
            "reserved_node_id",
        ]
        guidance = build_validation_guidance(codes)

        assert guidance is not None
        for code in codes:
            explanation, suggested_fix = explain_validation_code(code)
            assert guidance["codes"][code] == {"explanation": explanation, "suggested_fix": suggested_fix}


class TestValidationGuidanceCustody:
    def test_provider_sees_the_text_but_persistence_sees_a_placeholder(self) -> None:
        """Declared ``_SafeResponseEnvelope``, so the audit projection collapses it.

        The provider payload (``ToolResult.to_dict``) carries the full
        catalogue text — that is the whole point of the field. The audit
        projection that reaches ``chat_messages.tool_calls`` must not: it
        collapses to a value-free placeholder, the same treatment
        ``validation.errors[].message`` gets. If a later manifest edit drops
        the ``_SafeResponseEnvelope`` declaration this fails, and the
        redaction snapshot's ``sensitive_path_count`` drops with it.
        """
        payload = _invalid_source_options_set_pipeline(_mock_catalog())
        explanation, suggested_fix = explain_validation_code("plugin_options_invalid")
        assert payload["validation_guidance"]["codes"]["plugin_options_invalid"] == {
            "explanation": explanation,
            "suggested_fix": suggested_fix,
        }

        persisted = redact_tool_call_response("set_pipeline", payload, telemetry=NoopRedactionTelemetry())

        assert persisted["validation_guidance"] == "<redacted-response-mapping>"
        assert persisted["validation"]["errors"][0]["message"] == "<redacted-response-text>"


class TestValidationGuidanceSeesTheNormalizedErrorSet:
    def test_state_errors_added_by_normalization_are_covered(self) -> None:
        """Guidance is derived AFTER ``normalize_tool_result_validation``.

        That function REPLACES ``validation`` with the revalidated state's
        entries concatenated onto the rejections, so a handler envelope that
        arrives carrying only its rejection gains the state's codes there.
        Deriving guidance before it runs covers the rejection alone and
        silently omits every code normalization introduces — this test builds
        exactly that envelope and fails if the order is swapped.
        """
        catalog = _mock_catalog()
        snapshot = PluginAvailabilitySnapshot.for_trained_operator(catalog)
        view = PolicyCatalogView.for_trained_operator(catalog, snapshot)
        state = _empty_state()

        # A handler-shaped envelope: one rejection whose code the catalogue
        # does NOT resolve, and no state entries yet. `_state_validation_withheld`
        # stays False, so normalization revalidates and appends the empty
        # state's own no_source_configured / no_sinks_configured entries.
        handler_result = ToolResult(
            success=False,
            updated_state=state,
            validation=ValidationSummary(
                is_valid=False,
                errors=(
                    ValidationEntry(
                        component="rejected_mutation",
                        message="synthetic rejection",
                        severity="high",
                        error_code="code_the_catalogue_does_not_know",
                    ),
                ),
            ),
            affected_nodes=(),
        )
        assert build_validation_guidance(entry.error_code for entry in handler_result.validation.errors) == {
            "codes": {},
        }, "precondition: the pre-normalization set resolves to nothing"

        finalized = finalize_tool_result(
            handler_result,
            prior_state=state,
            tool_name="set_source",
            catalog=view,
            context=_trained_context(view, snapshot),
            prior_validation=state.validate(),
        )

        codes = {entry.error_code for entry in finalized.validation.errors if entry.error_code}
        assert "no_source_configured" in codes, codes
        assert finalized.validation_guidance is not None
        covered = set(finalized.validation_guidance["codes"])
        assert {code for code in codes if explain_validation_code(code) is not None} == covered
        assert "no_source_configured" in covered


class TestValidationGuidanceIsScopedToMutations:
    def test_a_failed_discovery_tool_carries_no_guidance_key(self) -> None:
        """Discovery envelopes answer to their own ``extra="forbid"`` response models.

        ``get_blob_content`` is bound to ``GetBlobContentResponseModel``, which
        does not admit the key; an unscoped augmentation would fail its
        response path closed rather than help anyone.
        """
        result = execute_tool(
            "get_plugin_schema",
            {"plugin_type": "source", "name": "definitely_not_a_plugin"},
            _empty_state(),
            _mock_catalog(),
        )
        payload = result.to_dict()
        assert result.success is False, payload
        assert "validation_guidance" not in payload
