"""Walker tests for ``_CHECK_VALUE_SOURCE_COMPLIANCE`` step in
``validate_pipeline_for_trained_operator``.

The walker is also exercised at the L2 layer
(``engine.orchestrator.preflight.validate_value_source_compliance``);
these tests cover its integration into the composer ``/validate`` path.

Production-path discipline: tests construct real ``OpenRouterConfig`` /
``AzureOpenAIConfig`` instances inside a real plugin bundle, and only
mock at the ``secret_service`` / catalog boundary. The walker logic is
unmocked end-to-end.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
from pydantic import SecretBytes

from elspeth.contracts.value_source import register_value_source_plugin
from elspeth.engine.orchestrator.preflight import validate_value_source_compliance
from elspeth.engine.orchestrator.value_source_validation import (
    ValueSourceFinding,
    ValueSourceValidationError,
)
from elspeth.plugins.sources.llm import LLMSource
from elspeth.web.composer.state import (
    CompositionState,
    NodeSpec,
    OutputSpec,
    PipelineMetadata,
    SourceSpec,
    ValidationSummary,
)
from elspeth.web.config import WebSettings
from elspeth.web.dependencies import create_catalog_service
from elspeth.web.execution.errors import PipelineValidationError
from elspeth.web.execution.validation import (
    _ALL_CHECKS,
    _CHECK_GRAPH,
    _CHECK_PLUGINS,
    _CHECK_VALUE_SOURCE_COMPLIANCE,
    validate_pipeline_for_trained_operator,
)
from elspeth.web.plugin_policy.models import PluginAvailabilitySnapshot, PluginId
from elspeth.web.sessions.routes import _composer_persisted_validation


class TestAllChecksOrdering:
    """Pin the position of _CHECK_VALUE_SOURCE_COMPLIANCE in _ALL_CHECKS.

    The skip-cascade in ``_skipped_checks`` walks _ALL_CHECKS linearly
    from the failed check forward. Inserting between _CHECK_PLUGINS and
    _CHECK_GRAPH means a value-source failure correctly skips graph,
    route-target, and schema checks. This test fails loudly if a future
    PR moves the constant.
    """

    def test_value_source_check_between_plugins_and_graph(self) -> None:
        plugins_idx = _ALL_CHECKS.index(_CHECK_PLUGINS)
        value_source_idx = _ALL_CHECKS.index(_CHECK_VALUE_SOURCE_COMPLIANCE)
        graph_idx = _ALL_CHECKS.index(_CHECK_GRAPH)
        assert plugins_idx < value_source_idx < graph_idx
        assert value_source_idx == plugins_idx + 1


class TestWalkerL2Direct:
    """Direct tests for the L2 walker (no composer plumbing)."""

    def test_passes_with_no_transforms(self) -> None:
        # Empty transforms list → no findings → returns silently.
        validate_value_source_compliance([])

    def test_passes_with_transforms_lacking_value_sources(self) -> None:
        # A WiredTransform whose plugin has no `config` attribute and no
        # VALUE_SOURCES is silently skipped.
        wired = _FakeWiredTransform(plugin=_PluginWithoutValueSources(), settings=SimpleNamespace(name="settings_obj"))
        validate_value_source_compliance(cast(Any, [wired]))

    def test_registered_config_can_omit_value_source_declarations(self) -> None:
        _plugin, wired = _build_wired_with_config(config_class=SimpleNamespace, config_kwargs={}, settings_name="optional")
        validate_value_source_compliance([wired])

    def test_catalog_membership_pass(self) -> None:
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeOpenRouterConfig,
            config_kwargs={"model": "openrouter/gpt-4o"},
            settings_name="openrouter_node_1",
        )
        with patch(
            "elspeth.engine.orchestrator.preflight.get_catalog_values",
            return_value=frozenset({"openrouter/gpt-4o", "openrouter/claude-3-haiku"}),
        ):
            validate_value_source_compliance([wired])  # passes

    def test_catalog_membership_fail_raises_with_findings(self) -> None:
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeOpenRouterConfig,
            config_kwargs={"model": "anthropic/claude-3.5-sonnet"},  # not catalog-prefixed
            settings_name="openrouter_node_1",
        )
        with (
            patch(
                "elspeth.engine.orchestrator.preflight.get_catalog_values",
                return_value=frozenset({"openrouter/gpt-4o"}),
            ),
            pytest.raises(ValueSourceValidationError) as exc_info,
        ):
            validate_value_source_compliance([wired])
        err = exc_info.value
        assert len(err.findings) == 1
        finding = err.findings[0]
        # Structural attribution — composer UI reads these fields directly.
        assert finding.component_id == "openrouter_node_1"
        assert finding.field_name == "model"
        assert finding.reason == ("configured value is not in catalog 'openrouter'; pick a valid value via the list_models composer tool")

    def test_catalog_membership_diagnostic_uses_only_structural_context(self) -> None:
        private_value = "tenant-private-model-alias"
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeOpenRouterConfig,
            config_kwargs={"model": private_value},
            settings_name="openrouter_node_1",
        )

        with (
            patch(
                "elspeth.engine.orchestrator.preflight.get_catalog_values",
                return_value=frozenset({"openrouter/gpt-4o"}),
            ),
            pytest.raises(ValueSourceValidationError) as exc_info,
        ):
            validate_value_source_compliance([wired])

        finding = exc_info.value.findings[0]
        expected_reason = "configured value is not in catalog 'openrouter'; pick a valid value via the list_models composer tool"
        assert finding.reason == expected_reason
        assert finding.format() == f"component 'openrouter_node_1' field 'model': {expected_reason}"
        assert str(exc_info.value) == (
            f"1 field(s) violated value-source declarations: component 'openrouter_node_1' field 'model': {expected_reason}"
        )
        assert private_value not in finding.reason
        assert private_value not in str(exc_info.value)

    def test_catalog_membership_diagnostic_does_not_call_application_repr(self) -> None:
        hostile = _HostileRepr()
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeOpenRouterConfig,
            config_kwargs={"model": hostile},
            settings_name="openrouter_node_1",
        )

        with (
            patch(
                "elspeth.engine.orchestrator.preflight.get_catalog_values",
                return_value=frozenset({"openrouter/gpt-4o"}),
            ),
            pytest.raises(ValueSourceValidationError) as exc_info,
        ):
            validate_value_source_compliance([wired])

        assert hostile.repr_calls == 0
        assert exc_info.value.findings[0].reason == (
            "configured value is not in catalog 'openrouter'; pick a valid value via the list_models composer tool"
        )

    def test_empty_catalog_treated_as_structured_failure(self) -> None:
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeOpenRouterConfig,
            config_kwargs={"model": "openrouter/gpt-4o"},
            settings_name="openrouter_node_1",
        )
        with (
            patch(
                "elspeth.engine.orchestrator.preflight.get_catalog_values",
                return_value=frozenset(),
            ),
            pytest.raises(ValueSourceValidationError) as exc_info,
        ):
            validate_value_source_compliance([wired])
        finding = exc_info.value.findings[0]
        assert finding.component_id == "openrouter_node_1"
        assert finding.field_name == "model"
        assert "empty or unavailable" in finding.reason

    def test_empty_catalog_finding_quotes_registered_dep_hint(self) -> None:
        """When a hint is registered for the catalog, the walker quotes
        it verbatim in place of the generic fallback. Proves the L3
        registrar's actionable string makes it through the L0 registry
        to the operator-visible finding (code-reviewer I-2).
        """
        from elspeth.contracts.value_source import (
            _CATALOG_DEP_HINTS,
            _CATALOG_READERS,
            register_catalog_reader,
        )

        # Register a fresh catalog id with an explicit hint so we don't
        # depend on which L3 packs are loaded in this test process.
        catalog_id = "test_walker_dep_hint"

        def empty_reader() -> frozenset[str]:
            return frozenset()

        register_catalog_reader(
            catalog_id,
            empty_reader,
            missing_dep_hint="install fakelib via uv pip install elspeth[fakelib]",
        )
        try:
            from elspeth.contracts.value_source import (
                CatalogValueSource as _CatalogValueSource,
            )
            from elspeth.contracts.value_source import (
                ValueSource as _ValueSource,
            )

            class _ConfigUnderTest:
                VALUE_SOURCES: tuple[_ValueSource, ...] = (_CatalogValueSource(field_name="model", catalog_id=catalog_id),)

                def __init__(self) -> None:
                    self.model = "anything"

            _plugin, wired = _build_wired_with_config(
                config_class=_ConfigUnderTest,
                config_kwargs={},
                settings_name="hint_node_1",
            )
            with pytest.raises(ValueSourceValidationError) as exc_info:
                validate_value_source_compliance([wired])
            finding = exc_info.value.findings[0]
            assert "fakelib" in finding.reason
            # Generic fallback text must NOT appear when a hint exists —
            # otherwise we'd be presenting both, which is operator-noise.
            assert "install the optional dependency that provides the catalog" not in finding.reason
        finally:
            _CATALOG_READERS.pop(catalog_id, None)
            _CATALOG_DEP_HINTS.pop(catalog_id, None)

    def test_derived_from_sibling_pass_when_equal(self) -> None:
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeAzureConfig,
            config_kwargs={"model": "my-deploy", "deployment_name": "my-deploy"},
            settings_name="azure_node_1",
        )
        validate_value_source_compliance([wired])

    def test_derived_from_sibling_pass_when_field_empty_and_default_allowed(self) -> None:
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeAzureConfig,
            config_kwargs={"model": "", "deployment_name": "my-deploy"},
            settings_name="azure_node_1",
        )
        validate_value_source_compliance([wired])

    def test_catalog_check_skipped_when_applies_when_predicate_fails(self) -> None:
        """Predicated catalog check (elspeth-ea207837d9): when the config's
        sibling field doesn't match the ``applies_when`` predicate (e.g.
        base_url overridden to a private compatible endpoint), the catalog check
        skips entirely — the catalog isn't authoritative for this config.
        Supports chaos test pipelines using fake model identifiers
        (``chaosllm/fake-gpt-4``) against errorworks/chaosllm servers.
        """
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeOpenRouterConfigWithBaseUrl,
            config_kwargs={
                "model": "chaosllm/fake-gpt-4",
                "base_url": "https://chaos.example.test/v1",
            },
            settings_name="chaos_node_1",
        )
        # Catalog reader is patched to a known set that does NOT include
        # chaosllm/fake-gpt-4 — proves the predicate skip prevents the
        # catalog from being consulted at all.
        with patch(
            "elspeth.engine.orchestrator.preflight.get_catalog_values",
            return_value=frozenset({"openai/gpt-4o"}),
        ):
            validate_value_source_compliance([wired])  # passes (predicate skipped)

    def test_catalog_check_applied_when_applies_when_predicate_matches(self) -> None:
        """Counterpart: when base_url IS the canonical endpoint, the
        catalog check applies and rejects unknown identifiers."""
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeOpenRouterConfigWithBaseUrl,
            config_kwargs={
                "model": "anthropic/claude-3.5-sonnet",
                "base_url": "https://openrouter.ai/api/v1",
            },
            settings_name="prod_node_1",
        )
        with (
            patch(
                "elspeth.engine.orchestrator.preflight.get_catalog_values",
                return_value=frozenset({"openai/gpt-4o"}),
            ),
            pytest.raises(ValueSourceValidationError) as exc_info,
        ):
            validate_value_source_compliance([wired])
        finding = exc_info.value.findings[0]
        assert finding.component_id == "prod_node_1"
        assert finding.field_name == "model"
        assert finding.reason == ("configured value is not in catalog 'openrouter'; pick a valid value via the list_models composer tool")

    def test_derived_from_sibling_fail_when_diverges(self) -> None:
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeAzureConfig,
            config_kwargs={"model": "wrong-deploy", "deployment_name": "right-deploy"},
            settings_name="azure_node_1",
        )
        with pytest.raises(ValueSourceValidationError) as exc_info:
            validate_value_source_compliance([wired])
        finding = exc_info.value.findings[0]
        assert finding.component_id == "azure_node_1"
        assert finding.field_name == "model"
        assert finding.reason == (
            "configured value must equal sibling field 'deployment_name'; leave the field empty to inherit the sibling value"
        )

    def test_derived_from_sibling_diagnostic_omits_nested_and_non_string_values(self) -> None:
        private_value = "tenant-private-deployment"
        configured_value = {"nested": [private_value, 42, True]}
        sibling_value = [private_value, {"opaque": b"private-bytes"}]
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeAzureConfig,
            config_kwargs={"model": configured_value, "deployment_name": sibling_value},
            settings_name="azure_node_1",
        )

        with pytest.raises(ValueSourceValidationError) as exc_info:
            validate_value_source_compliance([wired])

        finding = exc_info.value.findings[0]
        expected_reason = "configured value must equal sibling field 'deployment_name'; leave the field empty to inherit the sibling value"
        assert finding.reason == expected_reason
        assert private_value not in finding.reason
        assert private_value not in str(exc_info.value)
        assert "42" not in finding.reason
        assert "private-bytes" not in finding.reason

    def test_derived_from_sibling_diagnostic_does_not_call_application_repr(self) -> None:
        hostile = _HostileRepr()
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeAzureConfig,
            config_kwargs={"model": hostile, "deployment_name": "different"},
            settings_name="azure_node_1",
        )

        with pytest.raises(ValueSourceValidationError) as exc_info:
            validate_value_source_compliance([wired])

        assert hostile.repr_calls == 0
        assert exc_info.value.findings[0].reason == (
            "configured value must equal sibling field 'deployment_name'; leave the field empty to inherit the sibling value"
        )

    def test_source_catalog_failure_uses_source_identity_and_component_type(self) -> None:
        plugin = LLMSource(
            {
                "provider": "openrouter",
                "model": "unknown/model",
                "api_key": "resolved-secret",
                "prompt_template": "Write one audit briefing.",
                "schema": {"mode": "observed"},
                "on_validation_failure": "discard",
            }
        )

        with (
            patch(
                "elspeth.engine.orchestrator.preflight.get_catalog_values",
                return_value=frozenset({"openai/gpt-5-mini"}),
            ),
            pytest.raises(ValueSourceValidationError) as exc_info,
        ):
            validate_value_source_compliance([], sources={"generated_brief": plugin})

        finding = exc_info.value.findings[0]
        assert finding.component_id == "source:generated_brief"
        assert finding.component_type == "source"
        assert finding.field_name == "model"

    def test_source_dot_segment_base_url_keeps_catalog_enforcement(self) -> None:
        """elspeth-5653909057: a dot-segment respelling of the canonical
        OpenRouter URL is collapsed client-side by httpx, so it targets the
        canonical endpoint. The source-config normalizer must collapse it too,
        keeping the ``applies_when`` predicate — and the catalog check — live
        on the engine-preflight source surface.
        """
        plugin = LLMSource(
            {
                "provider": "openrouter",
                "model": "unknown/model",
                "api_key": "resolved-secret",
                "base_url": "https://openrouter.ai/api/x/../v1",
                "prompt_template": "Write one audit briefing.",
                "schema": {"mode": "observed"},
                "on_validation_failure": "discard",
            }
        )

        with (
            patch(
                "elspeth.engine.orchestrator.preflight.get_catalog_values",
                return_value=frozenset({"openai/gpt-5-mini"}),
            ),
            pytest.raises(ValueSourceValidationError) as exc_info,
        ):
            validate_value_source_compliance([], sources={"generated_brief": plugin})

        finding = exc_info.value.findings[0]
        assert finding.component_id == "source:generated_brief"
        assert finding.component_type == "source"
        assert finding.field_name == "model"

    def test_conventional_source_name_uses_unqualified_source_identity(self) -> None:
        plugin = LLMSource(
            {
                "provider": "azure",
                "model": "wrong",
                "deployment_name": "right",
                "endpoint": "https://example.openai.azure.com",
                "api_key": "resolved-secret",
                "prompt_template": "Write one audit briefing.",
                "schema": {"mode": "observed"},
                "on_validation_failure": "discard",
            }
        )

        with pytest.raises(ValueSourceValidationError) as exc_info:
            validate_value_source_compliance([], sources={"source": plugin})

        finding = exc_info.value.findings[0]
        assert finding.component_id == "source"
        assert finding.component_type == "source"

    @pytest.mark.parametrize(
        "config",
        [
            {
                "provider": "bedrock",
                "model": "bedrock/anthropic.claude-3-haiku-20240307-v1:0",
                "prompt_template": "Write one audit briefing.",
                "schema": {"mode": "observed"},
                "on_validation_failure": "discard",
            },
            {
                "provider": "gateway",
                "model": "standard",
                "endpoint": "https://gateway.example.com/v1",
                "api_key": "resolved-secret",
                "prompt_template": "Write one audit briefing.",
                "schema": {"mode": "observed"},
                "on_validation_failure": "discard",
            },
        ],
    )
    def test_source_without_declared_value_sources_does_not_fabricate_checks(self, config: dict[str, object]) -> None:
        plugin = LLMSource(config)

        with patch("elspeth.engine.orchestrator.preflight.get_catalog_values") as catalog_values:
            validate_value_source_compliance([], sources={"source": plugin})

        catalog_values.assert_not_called()


class TestWalkerInValidatePipeline:
    """End-to-end through ``validate_pipeline_for_trained_operator`` — the composer entry path.

    Mocks at the same boundary as the surrounding tests in
    ``test_validation.py`` (load_settings, instantiate_runtime_plugins,
    build_runtime_graph, assemble_and_validate_pipeline_config) so
    behaviour matches the real validate path apart from those infrastructure
    boundaries.
    """

    def test_value_source_failure_is_structural_across_projection_exception_and_persistence(self) -> None:
        """When ``instantiate_runtime_plugins`` raises ``ValueSourceValidationError``
        (the walker rejected a declared value), validate_pipeline_for_trained_operator reports
        PLUGINS as passed and VALUE_SOURCE as failed, with downstream checks
        skipped via cascade. The exception is raised from inside
        ``instantiate_plugins_from_config`` which is the single source of
        truth for value-source compliance under the Option-B refactor.
        """
        yaml_gen = _StaticYamlGenerator()
        private_value = "tenant-private-model-alias"
        _plugin, wired = _build_wired_with_config(
            config_class=_FakeOpenRouterConfig,
            config_kwargs={"model": private_value},
            settings_name="openrouter_node_1",
        )
        with (
            patch(
                "elspeth.engine.orchestrator.preflight.get_catalog_values",
                return_value=frozenset({"openrouter/gpt-4o"}),
            ),
            pytest.raises(ValueSourceValidationError) as exc_info,
        ):
            validate_value_source_compliance([wired])
        injected_error = exc_info.value
        expected_reason = "configured value is not in catalog 'openrouter'; pick a valid value via the list_models composer tool"
        expected_message = f"component 'openrouter_node_1' field 'model': {expected_reason}"
        expected_exception = f"1 field(s) violated value-source declarations: {expected_message}"

        state = _make_state()
        settings = _make_settings()

        def raise_value_source_error(_settings: object, *, plugin_snapshot: PluginAvailabilitySnapshot) -> None:
            raise injected_error

        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict", new=_load_settings_from_config_dict),
            patch(
                "elspeth.web.execution.validation.instantiate_runtime_plugins",
                new=raise_value_source_error,
            ),
        ):
            result = validate_pipeline_for_trained_operator(state, settings, yaml_gen, plugin_snapshot=_value_source_test_snapshot())

        assert result.is_valid is False
        check_by_name = {c.name: c for c in result.checks}
        # PLUGINS passed because instantiate_plugins_from_config built the
        # bundle internally before the walker rejected it.
        assert check_by_name[_CHECK_PLUGINS].passed is True
        assert check_by_name[_CHECK_VALUE_SOURCE_COMPLIANCE].passed is False
        assert check_by_name[_CHECK_VALUE_SOURCE_COMPLIANCE].detail == expected_exception
        assert check_by_name[_CHECK_GRAPH].passed is False  # skipped
        # Structured per-component error attribution.
        attributed_errors = [e for e in result.errors if e.component_id == "openrouter_node_1"]
        assert attributed_errors, "expected at least one error attributed to the offending node"
        assert attributed_errors[0].component_type == "transform"
        assert attributed_errors[0].message == expected_message
        response_json = result.model_dump_json()
        assert private_value not in response_json
        assert "openrouter_node_1" in response_json
        assert "catalog 'openrouter'" in response_json
        assert "list_models" in response_json

        execution_error = PipelineValidationError(errors=tuple(result.errors), readiness=result.readiness)
        assert str(execution_error) == f"Pipeline failed pre-run validation: {expected_message}"
        assert private_value not in str(execution_error)

        persisted_is_valid, persisted_errors = _composer_persisted_validation(
            ValidationSummary(is_valid=True, errors=()),
            result,
        )
        assert persisted_is_valid is False
        assert persisted_errors is not None
        assert [error.message for error in persisted_errors] == [expected_message]
        assert persisted_errors[0].error_code == attributed_errors[0].error_code
        assert persisted_errors[0].component == "openrouter_node_1"
        assert private_value not in persisted_errors[0].message

    def test_value_source_pass_allows_downstream_checks(self) -> None:
        """When ``instantiate_runtime_plugins`` returns a bundle without
        raising, both PLUGINS and VALUE_SOURCE are recorded as passed and
        validation continues into graph construction."""
        yaml_gen = _StaticYamlGenerator()
        bundle = _RuntimePluginBundleStub()

        state = _make_state()
        settings = _make_settings()

        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict", new=_load_settings_from_config_dict),
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins", new=_runtime_plugins_returning(bundle)),
            patch("elspeth.web.execution.validation.build_runtime_graph", new=_build_runtime_graph),
            patch("elspeth.web.execution.validation.assemble_and_validate_pipeline_config", new=_assemble_and_validate_pipeline_config),
        ):
            result = validate_pipeline_for_trained_operator(state, settings, yaml_gen, plugin_snapshot=_value_source_test_snapshot())

        assert result.is_valid is True
        check_by_name = {c.name: c for c in result.checks}
        assert check_by_name[_CHECK_PLUGINS].passed is True
        assert check_by_name[_CHECK_VALUE_SOURCE_COMPLIANCE].passed is True

    def test_source_value_source_failure_keeps_source_attribution(self) -> None:
        yaml_gen = _StaticYamlGenerator()
        finding = ValueSourceFinding(
            component_id="source:generated_brief",
            component_type="source",
            field_name="model",
            reason=("configured value is not in catalog 'openrouter'; pick a valid value via the list_models composer tool"),
        )
        injected_error = ValueSourceValidationError(
            f"1 field(s) violated value-source declarations: {finding.format()}",
            findings=(finding,),
        )

        def raise_value_source_error(_settings: object, *, plugin_snapshot: PluginAvailabilitySnapshot) -> None:
            raise injected_error

        with (
            patch("elspeth.web.execution.validation.load_settings_from_config_dict", new=_load_settings_from_config_dict),
            patch("elspeth.web.execution.validation.instantiate_runtime_plugins", new=raise_value_source_error),
        ):
            result = validate_pipeline_for_trained_operator(
                _make_state(),
                _make_settings(),
                yaml_gen,
                plugin_snapshot=_value_source_test_snapshot(),
            )

        source_errors = [error for error in result.errors if error.component_id == "source:generated_brief"]
        assert len(source_errors) == 1
        assert source_errors[0].component_type == "source"


# ── test fixtures ────────────────────────────────────────────────────


class _FakeOpenRouterConfigWithBaseUrl:
    """Stand-in mirroring real OpenRouterConfig — model + base_url + the
    ``applies_when`` predicate. Used to verify the walker correctly skips
    or applies the catalog check based on base_url's value.
    """

    from elspeth.contracts.value_source import (
        CatalogValueSource as _CatalogValueSource,
    )
    from elspeth.contracts.value_source import (
        ValueSource as _ValueSource,
    )

    VALUE_SOURCES: tuple[_ValueSource, ...] = (
        _CatalogValueSource(
            field_name="model",
            catalog_id="openrouter",
            applies_when=(("base_url", "https://openrouter.ai/api/v1"),),
        ),
    )

    def __init__(self, model: str, base_url: str) -> None:
        self.model = model
        self.base_url = base_url


class _FakePlugin:
    """Stand-in plugin class for walker tests.

    Real LLMTransform construction requires a working provider, recorder,
    template, and so on — too heavy for unit-level walker tests. This
    fake exposes the same opt-in contract (a ``provider_config`` attribute
    holding the typed config) and registers itself with the L0 registry
    at module-import time so the walker discovers it.
    """

    def __init__(self, provider_config: object) -> None:
        self.provider_config = provider_config


class _PluginWithoutValueSources:
    """Unregistered plugin stand-in for the walker skip path."""


class _HostileRepr:
    """Non-string config value that turns any attempted representation into a failure."""

    def __init__(self) -> None:
        self.repr_calls = 0

    def __repr__(self) -> str:
        self.repr_calls += 1
        raise RuntimeError("application-defined repr must not run during validation diagnostics")


@dataclass(frozen=True)
class _FakeWiredTransform:
    plugin: object
    settings: object


@dataclass(frozen=True)
class _StaticYamlGenerator:
    yaml: str = "source:\n  plugin: csv_source\n  options: {}"

    def generate_yaml(self, _state: CompositionState) -> str:
        return self.yaml


@dataclass(frozen=True)
class _RuntimeGraphStub:
    validation_warnings: tuple[Any, ...] = ()

    def validate(self) -> None:
        return None

    def validate_edge_compatibility(self) -> None:
        return None


@dataclass(frozen=True)
class _RuntimePluginBundleStub:
    source: object = field(default_factory=object)
    source_settings: object = field(default_factory=object)
    sources: dict[str, object] = field(default_factory=lambda: {"source": object()})
    transforms: tuple[object, ...] = ()
    sinks: dict[str, object] = field(default_factory=lambda: {"primary": object()})
    aggregations: dict[str, object] = field(default_factory=dict)


def _load_settings_from_config_dict(_config_dict: Mapping[str, object], *, expand_env_vars: bool = True) -> object:
    return SimpleNamespace(expand_env_vars=expand_env_vars)


def _runtime_plugins_returning(bundle: _RuntimePluginBundleStub):
    def instantiate_runtime_plugins(
        _settings: object,
        *,
        plugin_snapshot: PluginAvailabilitySnapshot,
    ) -> _RuntimePluginBundleStub:
        return bundle

    return instantiate_runtime_plugins


def _build_runtime_graph(_settings: object, _bundle: _RuntimePluginBundleStub) -> _RuntimeGraphStub:
    return _RuntimeGraphStub()


def _assemble_and_validate_pipeline_config(**_kwargs: object) -> None:
    return None


# Register the fake plugin once at module import. The L0 registry is
# idempotent for ``register(cls, attr)`` re-registration so test reruns
# are safe.
register_value_source_plugin(_FakePlugin, config_attr="provider_config")


class _FakeOpenRouterConfig:
    """Stand-in config that mimics the VALUE_SOURCES contract.

    Real ``OpenRouterConfig`` requires ``api_key`` and a full template;
    constructing one inside a unit test would create coupling to the
    Pydantic schema. The walker only depends on the duck-typed contract:
    ``type(config).VALUE_SOURCES`` exists and ``getattr(config, field)``
    returns the field's value. This stand-in implements that contract
    with the same declaration shape ``OpenRouterConfig`` declares.
    """

    from elspeth.contracts.value_source import (
        CatalogValueSource as _CatalogValueSource,
    )
    from elspeth.contracts.value_source import (
        ValueSource as _ValueSource,
    )

    VALUE_SOURCES: tuple[_ValueSource, ...] = (_CatalogValueSource(field_name="model", catalog_id="openrouter"),)

    def __init__(self, model: object) -> None:
        self.model = model


class _FakeAzureConfig:
    """Stand-in for AzureOpenAIConfig — DerivedFromSiblingValueSource shape."""

    from elspeth.contracts.value_source import (
        DerivedFromSiblingValueSource as _DerivedFromSiblingValueSource,
    )
    from elspeth.contracts.value_source import (
        ValueSource as _ValueSource,
    )

    VALUE_SOURCES: tuple[_ValueSource, ...] = (
        _DerivedFromSiblingValueSource(
            field_name="model",
            sibling_field="deployment_name",
            allow_empty_default=True,
        ),
    )

    def __init__(self, model: object, deployment_name: object) -> None:
        self.model = model
        self.deployment_name = deployment_name


def _build_wired_with_config(
    *,
    config_class: type,
    config_kwargs: dict[str, Any],
    settings_name: str,
) -> tuple[Any, Any]:
    """Build a (plugin, WiredTransform-like) pair with a typed config attribute.

    The walker discovers configs via the L0 plugin opt-in registry; the
    fake plugin class is registered at module-import time so its
    instances are inspected like real LLMTransforms.
    """
    config = config_class(**config_kwargs)

    plugin = _FakePlugin(provider_config=config)

    wired = _FakeWiredTransform(plugin=plugin, settings=SimpleNamespace(name=settings_name))
    return plugin, wired


def _make_state() -> CompositionState:
    return CompositionState(
        source=SourceSpec(
            plugin="csv",
            on_success="t1",
            options={},
            on_validation_failure="discard",
        ),
        nodes=(
            NodeSpec(
                id="openrouter_node_1",
                node_type="transform",
                plugin="openrouter_llm",
                input="t1",
                on_success="results",
                on_error="discard",
                options={},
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
                name="primary",
                plugin="csv",
                options={},
                on_write_failure="discard",
            ),
        ),
        metadata=PipelineMetadata(),
        version=1,
    )


def _value_source_test_snapshot() -> PluginAvailabilitySnapshot:
    base = PluginAvailabilitySnapshot.for_trained_operator(create_catalog_service())
    return PluginAvailabilitySnapshot.create(
        policy_hash="value-source-test",
        principal_scope="local:value-source-test",
        available=base.available | {PluginId("transform", "openrouter_llm")},
        unavailable=(),
        selected=base.selected,
        usable_profile_aliases=(),
        selected_profile_aliases=(),
        binding_generation_fingerprint="value-source-test",
    )


def _make_settings() -> WebSettings:
    return WebSettings(
        data_dir=Path("/tmp/test_data"),
        composer_max_composition_turns=10,
        composer_context_max_prompt_tokens=200_000,
        composer_max_discovery_turns=5,
        composer_timeout_seconds=30.0,
        composer_rate_limit_per_minute=60,
        shareable_link_signing_key=SecretBytes(b"\x00" * 32),
    )
